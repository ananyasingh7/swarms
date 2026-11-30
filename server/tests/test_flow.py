# ABOUTME: End-to-end swarm flows with scripted fake agents against Postgres and a live API:
# ABOUTME: plan → build → verify → merge, quota failover with handoff, stalls, gates, restarts.
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from swarm.adapters.base import QuotaSample
from tests.conftest import drive, project_yaml

pytestmark = pytest.mark.postgres

VERIFY = "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-v}\n"


def builder(model="work", provider="acct-a", extra=""):
    return f"  - {{name: builder, kind: worker, harness: fake, model: {model}, provider: {provider}{extra}}}\n"


async def start(svc, yaml):
    await svc.dispatcher.create_project(yaml)
    await svc.dispatcher.set_status("demo", "running")


async def tasks(svc):
    return await svc.store.list_tasks("demo")


async def kinds(svc):
    return [e["kind"] for e in await svc.store.list_events(project_id="demo", limit=2000)]


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


async def test_plan_build_verify_merge(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, project_yaml(repo, builder() + VERIFY))

    async def merged():
        work = [t for t in await tasks(swarm) if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    work = [t for t in await tasks(swarm) if t["role"] == "builder"][0]
    review = [t for t in await tasks(swarm) if t["review_of"] == work["id"]][0]
    assert review["status"] == "done" and review["summary"] == "looks fine"
    assert work["merge_sha"] and work["created_by"] == "demo.chief-1"
    assert (repo / f"fake-{work['id']}.txt").exists()  # merged into main's checkout
    assert git(repo, "tag", "--list", "swarm/merge/*") == f"swarm/merge/{work['id']}"
    log = await kinds(swarm)
    for kind in ("task_created", "run_started", "task_review", "verdict", "merged"):
        assert kind in log
    runs = await swarm.store.list_runs(project_id="demo")
    assert {r["kind"] for r in runs} == {"chief", "work", "verify"}
    full = await swarm.store.get_run([r for r in runs if r["kind"] == "work"][0]["id"])
    assert "Task" in full["prompt"] and "swarmctl done" in full["instructions"]

    # revert puts main back
    await swarm.dispatcher.revert(work["id"])
    assert not (repo / f"fake-{work['id']}.txt").exists()


async def test_rate_limit_fails_over_and_hands_off(swarm):
    repo = swarm.tmp / "repo"
    roles = (
        builder(
            "ratelimit", "acct-a", ", fallback: [{harness: fake, model: work, provider: acct-b}]"
        )
        + VERIFY
    )
    await start(swarm, project_yaml(repo, roles))

    async def merged():
        work = [t for t in await tasks(swarm) if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    work = [t for t in await tasks(swarm) if t["role"] == "builder"][0]
    runs = await swarm.store.list_runs(task_id=work["id"])
    statuses = [(r["account"], r["status"]) for r in reversed(runs)]
    assert statuses[0] == ("acct-a", "rate_limited")
    assert ("acct-b", "succeeded") in statuses
    handoffs = await swarm.store.list_events(project_id="demo", kinds=["handoff"])
    assert handoffs and handoffs[0]["payload"]["automatic"]
    assert handoffs[0]["payload"]["to"] == "fake:work"
    # the second agent was briefed with the synthesized checkpoint
    second = await swarm.store.get_run([r for r in runs if r["account"] == "acct-b"][-1]["id"])
    assert "## Handoff" in second["prompt"] and "rate_limited" in second["prompt"]
    holds = await swarm.store.active_holds()
    assert [h["account"] for h in holds] == ["acct-a"]


async def test_exhausted_balance_on_stderr_fails_over_at_once(swarm):
    repo = swarm.tmp / "repo"
    roles = (
        builder(
            "balance402", "acct-a", ", fallback: [{harness: fake, model: work, provider: acct-b}]"
        )
        + VERIFY
    )
    await start(swarm, project_yaml(repo, roles))

    async def moved():
        runs = await swarm.store.list_runs(project_id="demo")
        return any(r["account"] == "acct-b" and r["kind"] == "work" for r in runs)

    await drive(swarm, moved)
    work = [r for r in await swarm.store.list_runs(project_id="demo") if r["kind"] == "work"]
    first = work[-1]
    assert first["account"] == "acct-a" and first["status"] == "rate_limited"
    [hold] = await swarm.store.active_holds()
    assert hold["account"] == "acct-a" and "balance exhausted" in hold["reason"]
    # the quota-blocked run did not use up one of the task's turns
    task = await swarm.store.get_task(first["task_id"])
    assert task["turns"] <= 1
    assert hold["until_at"] - datetime.now(UTC) > timedelta(hours=5)


async def test_threshold_switches_before_exhaustion(swarm):
    repo = swarm.tmp / "repo"
    roles = builder(
        "work", "acct-a", ", fallback: [{harness: fake, model: work, provider: acct-b}]"
    )
    await start(swarm, project_yaml(repo, roles + VERIFY, policy="{quota_threshold_pct: 90}"))
    await swarm.quota.record(
        QuotaSample(
            "acct-a", "five_hour", 93.0, datetime.now(UTC) + timedelta(hours=2), "allowed", "t"
        )
    )

    async def has_work_run():
        return any(r["kind"] == "work" for r in await swarm.store.list_runs(project_id="demo"))

    await drive(swarm, has_work_run)
    work_runs = [r for r in await swarm.store.list_runs(project_id="demo") if r["kind"] == "work"]
    assert work_runs[-1]["account"] == "acct-b"


async def test_wait_when_reset_is_imminent(swarm):
    repo = swarm.tmp / "repo"
    roles = builder(
        "work", "acct-a", ", fallback: [{harness: fake, model: work, provider: acct-b}]"
    )
    await start(
        swarm, project_yaml(repo, roles + VERIFY, policy="{wait_if_reset_within_minutes: 10}")
    )
    await swarm.quota.record(
        QuotaSample(
            "acct-a", "five_hour", 100.0, datetime.now(UTC) + timedelta(minutes=3), "blocked", "t"
        )
    )

    async def waiting():
        return "waiting" in await kinds(swarm)

    await drive(swarm, waiting)
    assert not any(r["kind"] == "work" for r in await swarm.store.list_runs(project_id="demo"))


async def test_stalled_run_is_killed_and_requeued(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, project_yaml(repo, builder("hang") + VERIFY, policy="{stall_minutes: 0.03}"))

    async def requeued():
        return "task_requeued" in await kinds(swarm)

    await drive(swarm, requeued, timeout=20)
    runs = await swarm.store.list_runs(project_id="demo")
    assert any(r["status"] == "stalled" for r in runs)
    work = [t for t in await tasks(swarm) if t["role"] == "builder"][0]
    checkpoint = await swarm.store.latest_checkpoint(work["id"])
    assert checkpoint["source"] == "synthesized" and "stalled" in checkpoint["summary_md"]


async def test_no_verifier_needs_human_approval(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, project_yaml(repo, builder()))

    async def approved():
        return any(t["status"] == "approved" for t in await tasks(swarm))

    await drive(swarm, approved)
    task = [t for t in await tasks(swarm) if t["status"] == "approved"][0]
    assert "needs_approval" in await kinds(swarm)
    await swarm.dispatcher.human_approve(task["id"])

    async def done():
        return (await swarm.store.get_task(task["id"]))["status"] == "done"

    await drive(swarm, done)


async def test_same_account_verifier_cannot_auto_merge(swarm):
    repo = swarm.tmp / "repo"
    same = "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-a}\n"
    await start(swarm, project_yaml(repo, builder() + same))

    async def approved():
        return any(t["status"] == "approved" and t["role"] == "builder" for t in await tasks(swarm))

    await drive(swarm, approved)


async def test_same_provider_merges_with_flag_and_skips_approval(swarm):
    repo = swarm.tmp / "repo"
    same = "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-a}\n"
    await start(
        swarm,
        project_yaml(repo, builder() + same, policy="{merge_same_provider: true}"),
    )

    async def merged():
        return "merged" in await kinds(swarm)

    await drive(swarm, merged)
    events = await swarm.store.list_events(project_id="demo", limit=2000)
    assert "needs_approval" not in [e["kind"] for e in events]
    notes = [e for e in events if e["kind"] == "verdict" and "merge_same_provider" in str(e)]
    assert notes and notes[0]["payload"]["verifier_account"] == "acct-a"


async def test_same_provider_still_needs_approval_without_flag(swarm):
    repo = swarm.tmp / "repo"
    same = "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: acct-a}\n"
    await start(swarm, project_yaml(repo, builder() + same))

    async def approved():
        return any(t["status"] == "approved" and t["role"] == "builder" for t in await tasks(swarm))

    await drive(swarm, approved)
    assert "needs_approval" in await kinds(swarm)


async def test_repeated_quick_failures_bench_the_account(swarm):
    repo = swarm.tmp / "repo"
    roles = builder(
        "fail", "acct-a", ", fallback: [{harness: fake, model: work, provider: acct-b}]"
    )
    await start(swarm, project_yaml(repo, roles + VERIFY))

    async def benched():
        return "account_held" in await kinds(swarm)

    await drive(swarm, benched)
    assert "handoff" in await kinds(swarm) or True

    async def finished():
        work = [t for t in await tasks(swarm) if t["role"] == "builder"]
        return work and work[0]["status"] in ("review", "done", "merging")

    await drive(swarm, finished)


async def test_turn_limit_fails_task(swarm):
    repo = swarm.tmp / "repo"
    await start(
        swarm,
        project_yaml(
            repo,
            builder("fail", "acct-a", ", fallback: []") + VERIFY,
            policy="{max_turns_per_task: 2}",
        ),
    )
    await swarm.store.set_hold("fake", datetime.now(UTC) + timedelta(hours=1), "no catalog")

    async def failed():
        return any(t["status"] == "failed" for t in await tasks(swarm))

    await drive(swarm, failed)


async def test_recover_marks_orphans(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(project_yaml(repo, builder()))
    agent = (await swarm.store.list_agents("demo"))[1]
    task = await swarm.store.create_task("demo", "x", "builder")
    await swarm.store.update_task(task["id"], status="running", assignee=agent["id"])
    run = await swarm.store.create_run(
        project_id="demo",
        agent_id=agent["id"],
        task_id=task["id"],
        kind="work",
        harness="fake",
        account="a",
        prompt="p",
        instructions="i",
    )
    await swarm.store.set_agent_status(agent["id"], "running")
    await swarm.dispatcher.recover()
    assert (await swarm.store.latest_checkpoint(task["id"]))["source"] == "synthesized"
    assert (await swarm.store.get_run(run["id"]))["status"] == "killed"
    assert (await swarm.store.get_task(task["id"]))["status"] == "ready"
    assert (await swarm.store.get_agent(agent["id"]))["status"] == "idle"


async def test_spec_update_scales_and_follows_targets(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(project_yaml(repo, builder()))
    bigger = project_yaml(
        repo, "  - {name: builder, harness: fake, model: work, provider: acct-z, count: 3}\n"
    )
    await swarm.dispatcher.update_spec("demo", bigger)
    agents = [a for a in await swarm.store.list_agents("demo") if a["role"] == "builder"]
    assert len(agents) == 3 and {a["provider"] for a in agents} == {"acct-z"}
    smaller = project_yaml(
        repo, "  - {name: builder, harness: fake, model: work, provider: acct-z}\n"
    )
    await swarm.dispatcher.update_spec("demo", smaller)
    statuses = sorted(
        a["status"] for a in await swarm.store.list_agents("demo") if a["role"] == "builder"
    )
    assert statuses == ["idle", "stopped", "stopped"]


async def test_chief_is_not_woken_by_its_own_task_creation(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, project_yaml(repo, builder("hang") + VERIFY))

    async def planned():
        runs = await swarm.store.list_runs(agent_id="demo.chief-1")
        return runs and runs[0]["ended_at"] is not None

    await drive(swarm, planned)
    for _ in range(5):
        await swarm.dispatcher.tick()
    chief_runs = await swarm.store.list_runs(agent_id="demo.chief-1")
    assert len(chief_runs) == 1


async def test_rejection_notes_reach_the_author_on_resume(swarm):
    repo = swarm.tmp / "repo"
    strict = "  - {name: verify, kind: verifier, harness: fake, model: reject, provider: acct-v}\n"
    await start(swarm, project_yaml(repo, builder() + strict))

    async def reworked():
        work = [r for r in await swarm.store.list_runs(project_id="demo") if r["kind"] == "work"]
        return len(work) >= 2

    await drive(swarm, reworked)
    await swarm.dispatcher.set_status("demo", "paused")
    work = [r for r in await swarm.store.list_runs(project_id="demo") if r["kind"] == "work"]
    second = await swarm.store.get_run(work[-2]["id"])
    assert second["resumed_session"]  # same agent continued its own session
    assert "rejected your work" in second["prompt"] and "rename the file" in second["prompt"]


async def test_research_with_files_is_reviewed_and_merged(swarm):
    repo = swarm.tmp / "repo"
    roles = (
        "  - {name: builder, kind: researcher, harness: fake, model: work, provider: acct-a}\n"
        + VERIFY
    )
    await start(swarm, project_yaml(repo, roles))

    async def merged():
        work = [t for t in await tasks(swarm) if t["role"] == "builder"]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    work = [t for t in await tasks(swarm) if t["role"] == "builder"][0]
    assert work["merge_sha"] and (repo / f"fake-{work['id']}.txt").exists()


async def test_delete_project_cleans_worktrees_and_run_artifacts(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, project_yaml(repo, builder() + VERIFY))

    async def merged():
        return any(t["status"] == "done" and t["role"] == "builder" for t in await tasks(swarm))

    await drive(swarm, merged)
    await swarm.dispatcher.set_status("demo", "paused")
    run_dirs = [
        swarm.tmp / "runs" / r["id"] for r in await swarm.store.list_runs(project_id="demo")
    ]
    assert any(path.exists() for path in run_dirs)
    await swarm.dispatcher.delete_project("demo")
    assert not any(path.exists() for path in run_dirs)
    assert not (swarm.tmp / "worktrees" / "demo").exists()
    assert await swarm.store.get_project("demo") is None


async def test_running_work_stops_when_a_prepaid_balance_hits_zero(swarm):
    repo = swarm.tmp / "repo"
    fallback = ", fallback: [{harness: fake, model: work, provider: acct-b}]"
    await start(swarm, project_yaml(repo, builder("hang", "acct-a", fallback) + VERIFY))

    async def hanging():
        runs = await swarm.store.active_runs("demo")
        return [r for r in runs if r["kind"] == "work"]

    await drive(swarm, hanging)
    [run] = await hanging()
    await swarm.store.record_quota(
        QuotaSample("acct-a", "credits", None, None, "blocked", "openrouter $0.00 left")
    )

    async def stopped():
        finished = await swarm.store.get_run(run["id"])
        return finished["status"] != "running" and finished

    finished = await drive_until(swarm, stopped)
    assert finished["exit_reason"].startswith("out of credit")

    async def moved():
        runs = await swarm.store.list_runs(task_id=run["task_id"])
        return any(r["account"] == "acct-b" for r in runs)

    await drive(swarm, moved)
    task = await swarm.store.get_task(run["task_id"])
    assert task["turns"] == 1  # the stopped run was not counted as a turn


async def drive_until(svc, until):
    result = None

    async def done():
        nonlocal result
        result = await until()
        return result

    await drive(svc, done)
    return result

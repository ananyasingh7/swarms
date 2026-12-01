# ABOUTME: Chief-directed teams: the chief routes tasks by agent or tier, idle agents stay idle,
# ABOUTME: reviewers come from another provider, goal edits wake the chief, delete kills runs.
import os
from datetime import UTC, datetime, timedelta

import pytest

from swarm.dispatcher import Dispatcher
from swarm.prompts import role_instructions
from swarm.spec import ProjectSpec, Target
from tests.conftest import drive

pytestmark = pytest.mark.postgres

CHEAP = "{harness: fake, model: work, provider: acct-a, tier: cheap}"
STRONG = "{harness: fake, model: verify, provider: acct-b, tier: strong}"


def team_yaml(repo, team, chief="{harness: fake, model: chief-team, provider: chief}"):
    members = "".join(f"  - {member}\n" for member in team)
    return f"project: demo\nrepo: {repo}\ngoal: build it\nchief: {chief}\nteam:\n{members}"


async def start(svc, text):
    await svc.dispatcher.create_project(text)
    await svc.dispatcher.set_status("demo", "running")


async def tasks(svc):
    return await svc.store.list_tasks("demo")


def test_team_spec_names_tiers_and_roster(tmp_path):
    spec = ProjectSpec.from_yaml(
        f"project: demo\nrepo: {tmp_path}\ngoal: g\nchief: claude:opus\n"
        'team: ["claude:sonnet", {harness: pi, model: "~z-ai/glm-flash-latest", '
        "provider: openrouter, count: 2}, codex]\n"
    )
    assert [(r.name, r.tier, r.count) for r in spec.roles] == [
        ("claude-sonnet", "strong", 1),
        ("pi-glm-flash-latest", "cheap", 2),
        ("codex", "strong", 1),
    ]
    assert spec.uses_team and spec.chief.model == "opus"
    text = role_instructions(spec, "chief", "chief")
    assert "demo.pi-glm-flash-latest-2 · pi:~z-ai/glm-flash-latest · cheap" in text
    assert text.index("demo.claude-sonnet-1") < text.index("demo.pi-glm-flash-latest-1")
    assert "cheapest tier" in text


def test_team_rejects_unknown_tier(tmp_path):
    with pytest.raises(ValueError, match="tier"):
        ProjectSpec.from_yaml(
            f"project: demo\nrepo: {tmp_path}\ngoal: g\nchief: claude\n"
            "team: [{harness: claude, tier: genius}]\n"
        )


async def test_chief_routes_by_tier_and_review_uses_other_provider(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, team_yaml(repo, [CHEAP, STRONG]))

    async def merged():
        work = [t for t in await tasks(swarm) if not t["review_of"]]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    work = next(t for t in await tasks(swarm) if not t["review_of"])
    review = next(t for t in await tasks(swarm) if t["review_of"])
    assert work["tier"] == "cheap" and work["why"] == "simple file write"
    assert work["assignee"] == "demo.fake-work-1"
    assert review["assignee"] == "demo.fake-verify-1"
    assert work["merge_sha"]


async def test_unassigned_tasks_wait_for_routing(swarm):
    repo = swarm.tmp / "repo"
    # A chief that never plans, so only the human's task exists.
    await start(
        swarm,
        team_yaml(repo, [CHEAP, STRONG], chief="{harness: fake, model: work, provider: chief}"),
    )
    task = await swarm.dispatcher.create_task("demo", "do it", None, "", [], "user")
    for _ in range(5):
        await swarm.dispatcher.tick()
    runs = await swarm.store.list_runs(task_id=task["id"])
    assert runs == [] and task["assignee"] is None
    await swarm.dispatcher.assign_task(task["id"], "fake-work-1", None, "cheap job", "user")

    async def ran():
        return await swarm.store.list_runs(task_id=task["id"])

    await drive(swarm, ran)
    assert (await ran())[0]["agent_id"] == "demo.fake-work-1"


async def test_assign_rejects_unknown_agent_and_self_review(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(team_yaml(repo, [CHEAP, STRONG]))
    task = await swarm.dispatcher.create_task("demo", "x", None, "", [], "user")
    with pytest.raises(ValueError, match="no team agent"):
        await swarm.dispatcher.assign_task(task["id"], "nobody-1", None, None, "user")
    with pytest.raises(ValueError, match="tier"):
        await swarm.dispatcher.create_task("demo", "x", None, "", [], "user", tier="genius")


async def test_goal_change_updates_spec_and_wakes_chief(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(team_yaml(repo, [CHEAP]))
    await swarm.dispatcher.project_done("demo", "finished")
    project = await swarm.dispatcher.update_goal("demo", "build it, then add a README")
    assert project["spec"]["goal"] == "build it, then add a README"
    assert "add a README" in project["spec_yaml"] and project["status"] == "running"
    events = await swarm.store.list_events(project_id="demo", kinds=["goal_changed"], limit=5)
    assert events[0]["payload"]["previous"] == "build it"
    assert swarm.dispatcher._is_news_for_chief(events[0], "demo.chief-1")


async def test_delete_project_kills_agent_processes(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(
        team_yaml(repo, ["{harness: fake, model: hang, provider: acct-a}"])
    )
    await swarm.dispatcher.set_status("demo", "running")
    await swarm.dispatcher.create_task("demo", "hang", None, "", [], "user", agent="fake-hang-1")

    async def hanging():
        runs = await swarm.store.active_runs("demo")
        return [r for r in runs if r["kind"] == "work" and r["pid"]]

    await drive(swarm, hanging)
    pid = (await hanging())[0]["pid"]
    await swarm.dispatcher.delete_project("demo")
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


async def test_chief_session_is_not_reset_by_tick_count(swarm):
    # Small fake-agent ticks stay under the measured cap, so the chief keeps resuming even past
    # max_session_turns: the reset follows measured context size, not how many ticks ran.
    repo = swarm.tmp / "repo"
    chief = "{harness: fake, model: chief-team, provider: chief, heartbeat_minutes: 0.001, max_session_turns: 2}"
    await swarm.dispatcher.create_project(team_yaml(repo, [CHEAP], chief=chief))
    await swarm.dispatcher.set_status("demo", "running")

    async def chief_runs():
        runs = await swarm.store.list_runs(agent_id="demo.chief-1", limit=10)
        done = [r for r in runs if r["ended_at"]]
        return done if len(done) >= 4 else None

    await drive(swarm, chief_runs)
    runs = sorted(await chief_runs(), key=lambda r: r["started_at"])[:4]
    assert [bool(r["resumed_session"]) for r in runs] == [False, True, True, True]


def test_chief_batches_routine_news_while_work_flows():
    act = Dispatcher._chief_should_act
    merged = {"kind": "merged", "payload": {}}
    flowing = [{"status": "running"}, {"status": "done"}]
    dry = [{"status": "done"}, {"status": "failed"}]
    assert act([merged], flowing) is False
    # A merge on a dry board is routine (the chief reviews it on the batch), not planning.
    assert act([merged], dry) is False
    assert act([{"kind": "task_done", "payload": {}}], dry) is True
    assert act([{"kind": "task_done", "payload": {}}], flowing) is False
    # Agent messages coalesce on the planning floor, even while work flows.
    assert act([{"kind": "message", "payload": {"from": "demo.w1"}}], flowing) is True
    assert act([{"kind": "verdict", "payload": {"approve": False}}], flowing) is True
    assert act([{"kind": "verdict", "payload": {"approve": True}}], flowing) is False


def test_urgent_news_and_unassigned_ready_tasks_bypass_the_debounce():
    urgent = Dispatcher._chief_is_urgent
    merged = {"kind": "merged", "payload": {}}
    flowing = [{"status": "running", "assignee": "w1"}]
    # The human's message is urgent; an agent's message coalesces on the planning floor.
    assert urgent([{"kind": "message", "payload": {"from": "user"}}], flowing) is True
    assert urgent([{"kind": "message", "payload": {"from": "demo.w1"}}], flowing) is False
    assert urgent([{"kind": "task_failed", "payload": {}}], flowing) is True
    assert urgent([merged], flowing) is False
    assert urgent([merged], [{"status": "ready", "assignee": None}]) is True
    assert urgent([merged], [{"status": "ready", "assignee": "w1"}]) is False


def test_chief_spec_defaults_to_a_two_minute_planning_floor():
    from swarm.spec import ChiefSpec

    chief = ChiefSpec(harness="fake", model="chief", provider="chief")
    assert chief.min_interval_seconds == 120


async def test_resume_uses_the_session_of_the_same_task(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(team_yaml(repo, [CHEAP, STRONG]))
    a = await swarm.dispatcher.create_task("demo", "a", None, "", [], "user", agent="fake-work-1")
    b = await swarm.dispatcher.create_task("demo", "b", None, "", [], "user", agent="fake-work-1")
    common = {
        "project_id": "demo",
        "agent_id": "demo.fake-work-1",
        "kind": "work",
        "harness": "fake",
        "model": "work",
        "provider": "acct-a",
        "account": "acct-a",
        "prompt": "p",
        "instructions": "i",
    }
    first = await swarm.store.create_run(task_id=a["id"], **common)
    ended = datetime.now(UTC)
    await swarm.store.update_run(
        first["id"], status="succeeded", session_id="sess-a", ended_at=ended
    )
    other = await swarm.store.create_run(task_id=b["id"], **common)
    await swarm.store.update_run(
        other["id"], status="succeeded", session_id="sess-b", ended_at=ended
    )
    target = Target(harness="fake", model="work", provider="acct-a")
    assert await swarm.dispatcher._task_session("demo.fake-work-1", a["id"], target) == "sess-a"
    moved = Target(harness="fake", model="verify", provider="acct-b")
    assert await swarm.dispatcher._task_session("demo.fake-work-1", a["id"], moved) is None


async def test_reviewer_without_a_verdict_is_nudged_then_replaced(swarm):
    repo = swarm.tmp / "repo"
    mute = "{harness: fake, model: mute-review, provider: acct-m, tier: standard}"
    good = "{harness: fake, model: verify, provider: acct-b, tier: strong}"
    text = team_yaml(repo, [CHEAP, mute, good]) + "policy: {max_review_turns: 2}\n"
    await start(swarm, text)

    async def merged():
        work = [t for t in await tasks(swarm) if not t["review_of"]]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    reviews = sorted(
        (t for t in await tasks(swarm) if t["review_of"]), key=lambda t: t["created_at"]
    )
    assert reviews[0]["assignee"] == "demo.fake-mute-review-1"
    assert reviews[0]["status"] == "cancelled" and "gave no verdict" in reviews[0]["summary"]
    assert reviews[1]["assignee"] == "demo.fake-verify-1" and reviews[1]["status"] == "done"
    runs = await swarm.store.list_runs(task_id=reviews[0]["id"])
    second = await swarm.store.get_run(sorted(runs, key=lambda r: r["started_at"])[1]["id"])
    assert "You have not recorded a verdict" in second["prompt"]


async def test_failed_review_hands_the_work_to_a_human(swarm):
    repo = swarm.tmp / "repo"
    await swarm.dispatcher.create_project(team_yaml(repo, [CHEAP, STRONG]))
    work = await swarm.dispatcher.create_task(
        "demo", "w", None, "", [], "user", agent="fake-work-1"
    )
    await swarm.store.update_task(work["id"], status="review")
    review = await swarm.store.create_task("demo", "Review: w", None, review_of=work["id"])
    project = await swarm.store.get_project("demo")
    await swarm.dispatcher._fail_task(project, review, "worktree setup failed")
    assert (await swarm.store.get_task(work["id"]))["status"] == "approved"


async def test_agent_roles_follow_the_work_they_do(swarm):
    repo = swarm.tmp / "repo"
    await start(swarm, team_yaml(repo, [CHEAP, STRONG]))

    async def merged():
        work = [t for t in await tasks(swarm) if not t["review_of"]]
        return work and work[0]["status"] == "done"

    await drive(swarm, merged)
    roles = await swarm.store.agent_roles("demo")
    assert roles["demo.fake-work-1"]["counts"] == {"engineer": 1}
    assert roles["demo.fake-verify-1"]["last"] == "reviewer"
    assert roles["demo.chief-1"]["counts"]["chief"] >= 1


async def test_frontier_failover_goes_sonnet_then_sol_never_opus_first(swarm):
    from swarm.policy import choose_replacement
    from swarm.quota import AccountHealth

    text = (
        "project: demo\nrepo: " + str(swarm.tmp / "repo") + "\ngoal: g\n"
        "chief: {harness: agy, model: gemini-4-neon-high}\n"
        "team:\n  - {harness: claude, model: claude-haiku-5-5}\n"
    )
    await swarm.dispatcher.create_project(text)
    chief = await swarm.store.get_agent("demo.chief-1")
    spec = ProjectSpec.from_yaml(text)
    options = swarm.dispatcher._options(spec, chief)
    labels = [o.label() for o in options]
    assert labels[:2] == ["claude:claude-sonnet-5-5", "codex:gpt-6.2-sol"]
    assert labels.index("claude:claude-opus-5-5") > labels.index("codex:gpt-6.2-sol")
    assert labels.index("claude:claude-haiku-5-5") > labels.index("codex:gpt-6.2-sol")
    account = swarm.dispatcher.runner.account_of
    out = {"antigravity-gemini"}

    def health(name):
        status = "exhausted" if name in out else "healthy"
        return AccountHealth(name, status, None, None, "")

    neon = Target(harness="agy", model="gemini-4-neon-high")
    assert choose_replacement(neon, options, account, health).label() == "claude:claude-sonnet-5-5"
    out.add("anthropic")  # Sonnet and Opus out (same account): Sol takes over
    assert choose_replacement(neon, options, account, health).label() == "codex:gpt-6.2-sol"
    out.discard("anthropic")
    sol = Target(harness="codex", model="gpt-6.2-sol")
    out.add("openai")  # and the other way round: Sonnet is still the first Claude stand-in
    assert choose_replacement(sol, options, account, health).label() == "claude:claude-sonnet-5-5"


async def test_returning_chief_reviews_the_stand_ins_decisions(swarm):
    await swarm.dispatcher.create_project(team_yaml(swarm.tmp / "repo", [CHEAP]))
    chief, bus = "demo.chief-1", swarm.bus
    away = {
        "from": "agy:gemini-4-neon-high",
        "to": "claude:claude-haiku-5-5",
        "reason": "auto: rate limited",
        "automatic": True,
    }
    await bus.emit("handoff", away, project_id="demo", agent_id=chief)
    await bus.emit(
        "task_created",
        {"title": "rewrite the parser", "agent": "demo.fake-work-1", "by": chief},
        project_id="demo",
    )
    await bus.emit("task_created", {"title": "user idea", "by": "user"}, project_id="demo")
    back = {
        "from": "claude:claude-haiku-5-5",
        "to": "agy:gemini-4-neon-high",
        "reason": "returned to home target after quota reset",
        "automatic": False,
    }
    await bus.emit("handoff", back, project_id="demo", agent_id=chief)
    review = await swarm.dispatcher._stand_in_review("demo", chief)
    assert "claude:claude-haiku-5-5 stood in as chief" in review
    assert "rewrite the parser" in review and "user idea" not in review
    await swarm.store.create_run(
        project_id="demo",
        agent_id=chief,
        task_id=None,
        kind="chief",
        harness="agy",
        account="a",
        prompt="p",
        instructions="i",
    )
    assert await swarm.dispatcher._stand_in_review("demo", chief) is None  # only once


async def test_agent_on_a_weak_stand_in_moves_up_to_its_tier(swarm):
    text = (
        "project: demo\nrepo: " + str(swarm.tmp / "repo") + "\ngoal: g\n"
        "chief: {harness: agy, model: gemini-4-neon-high}\n"
        "team:\n  - {harness: claude, model: claude-haiku-5-5}\n"
    )
    await swarm.dispatcher.create_project(text)
    chief = await swarm.store.get_agent("demo.chief-1")
    spec = ProjectSpec.from_yaml(text)
    assert swarm.dispatcher.tier_of(spec, chief) == "frontier"
    await swarm.store.set_agent_target(
        chief["id"], "claude", "claude-haiku-5-5", None, "auto: rate limited"
    )
    await swarm.store.set_hold("antigravity-gemini", datetime.now(UTC) + timedelta(hours=1), "out")
    chief = await swarm.store.get_agent("demo.chief-1")
    assert swarm.dispatcher.tier_of(spec, chief) == "frontier"  # not Haiku's tier
    project = await swarm.store.get_project("demo")
    target = await swarm.dispatcher.resolve_target(project, spec, chief, between_tasks=True)
    assert target.label() == "claude:claude-sonnet-5-5"  # mid tier first, never Opus by default

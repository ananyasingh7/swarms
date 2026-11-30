# ABOUTME: Unit tests for the pure decision logic: spec parsing, quota assessment, failover
# ABOUTME: choice, and prompt composition. No database or subprocesses.
from datetime import UTC, datetime, timedelta

import pytest

from swarm import prompts
from swarm.policy import Decision, candidates, choose_replacement, decide
from swarm.quota import AccountHealth, assess
from swarm.spec import Policy, ProjectSpec, Target

NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)

SPEC_YAML = """
project: demo
repo: /tmp/demo-repo
goal: build a thing
chief: {harness: claude, model: opus, fallback: ["codex", "hermes:grok-4.6"]}
roles:
  - {name: builder, kind: worker, count: 3, harness: claude, model: sonnet,
     fallback: ["opencode:openrouter/deepseek/deepseek-v4-flash", {harness: pi, model: x, provider: openrouter}]}
  - {name: verify, kind: verifier, harness: codex}
policy: {quota_threshold_pct: 85, merge: auto}
"""


def window(name, used, status="allowed", resets=NOW + timedelta(hours=1)):
    return {"window_name": name, "used_pct": used, "status": status, "resets_at": resets}


def test_spec_parses_targets_and_defaults():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    assert spec.chief.fallback[1] == Target(harness="hermes", model="grok-4.6")
    builder = spec.role("builder")
    assert builder.count == 3 and builder.fallback[1].provider == "openrouter"
    assert spec.policy.quota_threshold_pct == 85
    assert spec.policy.max_concurrent == 6


@pytest.mark.parametrize(
    "bad",
    [
        "project: Bad Name\nrepo: /x\ngoal: g\nchief: {harness: claude}",
        "project: ok\nrepo: /x\ngoal: g\nchief: {harness: nope}",
        "project: ok\nrepo: /x\ngoal: g\nchief: {harness: claude}\nroles: [{name: a, harness: claude}, {name: a, harness: codex}]",
        "project: ok\nrepo: /x\ngoal: g\nchief: {harness: claude}\nroles: [{name: chief, harness: claude}]",
        "- just a list",
    ],
)
def test_spec_rejects_bad_config(bad):
    with pytest.raises(ValueError):
        ProjectSpec.from_yaml(bad)


def test_assess_levels():
    assert assess("a", [], None, 90, NOW).status == "healthy"
    assert assess("a", [window("five_hour", 50)], None, 90, NOW).status == "healthy"
    throttled = assess("a", [window("five_hour", 50), window("seven_day", 92)], None, 90, NOW)
    assert throttled.status == "throttled" and throttled.used_pct == 92
    assert assess("a", [window("five_hour", 100)], None, 90, NOW).status == "exhausted"
    blocked = assess("a", [window("five_hour", 10, "blocked")], None, 90, NOW)
    assert blocked.status == "exhausted"


def test_assess_ignores_windows_that_already_reset():
    stale = window("five_hour", 100, "blocked", resets=NOW - timedelta(minutes=1))
    assert assess("a", [stale], None, 90, NOW).status == "healthy"


def test_assess_holds_and_budgets():
    hold = {"until_at": NOW + timedelta(minutes=10), "reason": "benched"}
    assert assess("a", [], hold, 90, NOW).status == "exhausted"
    expired = {"until_at": NOW - timedelta(minutes=10), "reason": "old"}
    assert assess("a", [], expired, 90, NOW).status == "healthy"
    over = assess("a", [], None, 90, NOW, spent_today=5.0, budget_usd=5.0)
    assert over.status == "exhausted" and "budget" in over.reason


def health(status, used=None, resets=None):
    return AccountHealth("x", status, used, resets, status)


def test_decide():
    policy = Policy(wait_if_reset_within_minutes=5)
    assert decide(health("healthy"), policy, NOW).action == "continue"
    assert decide(health("throttled", 95), policy, NOW).action == "switch"
    soon = decide(health("exhausted", 100, NOW + timedelta(minutes=3)), policy, NOW)
    assert soon == Decision("wait", "exhausted; resets soon", NOW + timedelta(minutes=3))
    later = decide(health("exhausted", 100, NOW + timedelta(hours=2)), policy, NOW)
    assert later.action == "switch"


ACCOUNTS = {
    "claude": "anthropic",
    "codex": "openai",
    "opencode": "openrouter",
    "pi": "openrouter",
    "hermes": "xai",
}


def account_of(target):
    return ACCOUNTS[target.harness]


def test_choose_replacement_prefers_order_and_skips_same_account():
    options = [
        Target(harness="claude", model="haiku"),
        Target(harness="opencode"),
        Target(harness="codex"),
    ]
    healths = {
        "anthropic": health("exhausted"),
        "openrouter": health("healthy"),
        "openai": health("healthy"),
    }
    chosen = choose_replacement(Target(harness="claude"), options, account_of, healths.get)
    assert chosen.harness == "opencode"


def test_choose_replacement_falls_back_to_least_used_throttled():
    options = [Target(harness="opencode"), Target(harness="codex")]
    healths = {"openrouter": health("throttled", 97), "openai": health("throttled", 91)}
    chosen = choose_replacement(Target(harness="claude"), options, account_of, healths.get)
    assert chosen.harness == "codex"
    none = choose_replacement(
        Target(harness="claude"),
        options,
        account_of,
        {"openrouter": health("exhausted"), "openai": health("exhausted")}.get,
    )
    assert none is None


def test_candidates_dedupes_in_priority_order():
    role = [Target(harness="codex")]
    project = [Target(harness="codex"), Target(harness="hermes")]
    ordered = candidates(role, project, (Target(harness="hermes"), Target(harness="pi")))
    assert [t.harness for t in ordered] == ["codex", "hermes", "pi"]


def test_prompts_cover_roles_and_handoff():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    chief = prompts.role_instructions(spec, "chief", "chief")
    assert "swarmctl task create" in chief and "build a thing" not in chief
    verifier = prompts.role_instructions(spec, "verify", "verifier")
    assert "swarmctl verdict" in verifier and "task create" not in verifier
    worker = prompts.role_instructions(spec, "builder", "worker")
    assert "swarmctl done" in worker and "Never push" in worker
    briefing = prompts.handoff_briefing(
        [{"agent_id": "demo.builder-1", "harness": "claude", "model": "sonnet"}],
        {"source": "agent", "summary_md": "did half"},
        ["almost there"],
        "1 commit",
        "rate limit",
    )
    assert "did half" in briefing and "claude:sonnet" in briefing and "rate limit" in briefing
    task = {"id": "t_1", "title": "T", "description": "D", "review_notes": "fix tests"}
    fresh = prompts.task_prompt(
        task,
        "/wt",
        "swarm/t_1",
        "main",
        [],
        briefing,
        continuing=False,
        agent_id="demo.builder-1",
        goal=spec.goal,
    )
    assert "fix tests" in fresh and "Handoff" in fresh
    assert "demo.builder-1" in fresh and fresh.count(spec.goal) == 1
    with_deps = prompts.task_prompt(
        task,
        "/wt",
        "b",
        "main",
        [],
        None,
        continuing=False,
        dependencies=[{"id": "t_0", "title": "Research", "summary": "Use 30 cities"}],
        agent_id="demo.builder-1",
        goal=spec.goal,
    )
    assert "Use 30 cities" in with_deps
    cont = prompts.task_prompt(
        task,
        "/wt",
        "b",
        "main",
        [{"from_agent": None, "body": "hurry"}],
        None,
        continuing=True,
        agent_id="demo.builder-1",
        goal=spec.goal,
    )
    assert "Continue the task" in cont and "hurry" in cont and spec.goal in cont
    first = prompts.chief_prompt(spec, "demo.chief-1", "board", ["task_done t_1"], [], first=True)
    assert "No tasks yet" in first and "task_done t_1" in first
    assert "You are demo.chief-1" in first and first.count(spec.goal) == 1


def test_same_role_agents_share_byte_identical_instructions():
    # role_instructions takes no per-agent input, so two builders (builder-1, builder-2)
    # resolve to the same bytes and can share one cached system prefix.
    import inspect

    assert "agent_id" not in inspect.signature(prompts.role_instructions).parameters
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    for role_name, kind in [("chief", "chief"), ("builder", "worker"), ("verify", "verifier")]:
        first_agent = prompts.role_instructions(spec, role_name, kind)
        second_agent = prompts.role_instructions(spec, role_name, kind)
        assert first_agent.encode() == second_agent.encode()
        assert "demo.builder-1" not in first_agent and "demo.builder-2" not in first_agent
        assert spec.goal not in first_agent

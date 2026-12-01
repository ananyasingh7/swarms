# ABOUTME: Adapter tests replaying stdout recorded from real headless runs of each harness.
import json
from pathlib import Path

import pytest

from swarm.adapters import RunSpec, build_registry
from swarm.adapters.codex import latest_rate_limits, rate_limit_samples

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def registry(tmp_path):
    return build_registry(tmp_path)


def replay(adapter, name, account="acct"):
    events = []
    for line in (FIXTURES / name).read_text().splitlines():
        events.extend(adapter.parse_line(line, account))
    return events


def kinds(events):
    return [event.kind for event in events]


def spec(tmp_path, **kw):
    base = dict(run_id="r1", prompt="do it", instructions="be good", cwd=tmp_path)
    base.update(kw)
    return RunSpec(**base)


FULL_AUTO_FLAGS = {
    "claude": "--dangerously-skip-permissions",
    "codex": "--dangerously-bypass-approvals-and-sandbox",
    "opencode": "--auto",
    "pi": "--approve",
    "hermes": "--yolo",
    "grok": "--always-approve",
    "agy": "--dangerously-skip-permissions",
}


@pytest.mark.parametrize("harness", sorted(FULL_AUTO_FLAGS))
def test_every_command_runs_with_full_permissions(registry, tmp_path, harness):
    adapter = registry[harness]
    for resume in (None, "sess-1"):
        argv = adapter.build_command(spec(tmp_path, resume_session=resume, model="m"))
        assert FULL_AUTO_FLAGS[harness] in argv


def test_grok_stream_resume_and_rules(registry, tmp_path):
    events = replay(registry["grok"], "grok_messages.jsonl")
    assert events[0].kind == "session" and events[0].data["session_id"]
    assert {"thinking", "tool_call", "tool_result", "text"} <= set(kinds(events))
    [result_event] = [event for event in events if event.kind == "tool_result"]
    # Grok wraps output as JSON with a byte array; the transcript wants readable text.
    assert result_event.data["output"].startswith("exit: 0\nerr.txt")
    assert result_event.data["is_error"] is False
    result = events[-1]
    assert result.kind == "result" and result.data["success"] and result.data["cost_usd"] > 0
    argv = registry["grok"].build_command(spec(tmp_path, resume_session="s1", model="grok-4.7"))
    assert argv[argv.index("--resume") + 1] == "s1" and argv[argv.index("-m") + 1] == "grok-4.7"
    assert argv[argv.index("--rules") + 1] == "be good"
    assert "bypassPermissions" in argv
    assert registry["grok"].provider_account("grok-4.7", None) == "xai"


def test_agy_stream_assembles_text_and_pairs_tools(registry, tmp_path):
    events = replay(registry["agy"], "agy.jsonl")
    assert events[0].kind == "session" and events[0].data["session_id"]
    texts = [e.data["text"] for e in events if e.kind == "text"]
    assert texts[0] == "DONE"
    assert texts[-1].startswith("Earlier, I created a file named") and texts[-1].endswith('"hi".')
    calls = [e for e in events if e.kind == "tool_call"]
    results = [e for e in events if e.kind == "tool_result"]
    assert [c.data["id"] for c in calls] == [r.data["id"] for r in results]
    assert [r.data["is_error"] for r in results] == [False, True]  # cat missing.txt fails
    assert [e.data["success"] for e in events if e.kind == "result"] == [True, True]
    argv = registry["agy"].build_command(
        spec(tmp_path, resume_session="c1", model="gemini-4-neon-high")
    )
    assert argv[argv.index("--conversation") + 1] == "c1"
    assert registry["agy"].provider_account("gemini-3.8-flash-low", None) == "antigravity-gemini"
    assert (
        registry["agy"].provider_account("claude-opus-5-5-high", None) == "antigravity-claude-gpt"
    )


def test_agy_error_line_fails_the_run(registry):
    events = registry["agy"].parse_line('error: invalid model selection (--model "x")', "g")
    assert [e.kind for e in events] == ["error", "result"]
    assert events[1].data["success"] is False


def test_claude_stream(registry):
    events = replay(registry["claude"], "claude_tool.jsonl")
    assert kinds(events)[0] == "session"
    assert events[0].data["session_id"]
    assert "tool_call" in kinds(events) and "tool_result" in kinds(events)
    quota = [event.quota for event in events if event.kind == "quota"]
    assert {sample.window for sample in quota} == {"five_hour", "seven_day"}
    assert all(0 <= sample.used_pct <= 100 for sample in quota)
    assert quota[0].resets_at.year >= 2026
    result = [event for event in events if event.kind == "result"][-1]
    assert result.data["success"] and result.data["cost_usd"] > 0


def test_claude_rejected_rate_limit_becomes_rate_limited(registry):
    line = json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "rejected",
                "resetsAt": 1795768800,
                "rateLimitType": "five_hour",
                "unifiedWindows": {"five_hour": {"utilization": 1.0, "status": "rejected"}},
            },
        }
    )
    events = registry["claude"].parse_line(line, "anthropic")
    assert kinds(events) == ["quota", "rate_limited"]
    assert events[1].quota.status == "blocked" and events[1].quota.resets_at


def test_claude_command_resume_and_system_prompt(registry, tmp_path):
    argv = registry["claude"].build_command(spec(tmp_path, resume_session="abc", model="sonnet"))
    assert argv[argv.index("--resume") + 1] == "abc"
    assert argv[argv.index("--append-system-prompt") + 1] == "be good"
    assert argv[2] == "do it"


def test_codex_stream_and_rollout(registry, tmp_path):
    events = replay(registry["codex"], "codex_tool.jsonl")
    assert kinds(events)[0] == "session"
    assert "error" not in kinds(events)  # config warnings are noise, not errors
    assert "tool_call" in kinds(events) and "tool_result" in kinds(events)
    assert events[-1].kind == "result"
    limits = latest_rate_limits(FIXTURES / "codex_rollout_tail.jsonl")
    samples = rate_limit_samples(limits, "openai")
    assert [sample.window for sample in samples] == ["five_hour", "seven_day"]
    assert samples[0].used_pct == 78.0


def test_codex_resume_command_puts_prompt_last(registry, tmp_path):
    argv = registry["codex"].build_command(spec(tmp_path, resume_session="t1"))
    assert argv[:4] == ["codex", "exec", "resume", "t1"]
    assert argv[-1] == "do it"  # no instructions resent on resume
    fresh = registry["codex"].build_command(spec(tmp_path))
    assert fresh[-1].startswith("be good")


async def test_codex_after_run_reads_rollout(tmp_path):
    sessions = tmp_path / "2026" / "11"
    sessions.mkdir(parents=True)
    (sessions / "rollout-x-abc.jsonl").write_text(
        (FIXTURES / "codex_rollout_tail.jsonl").read_text()
    )
    adapter = build_registry(tmp_path)["codex"]
    events = await adapter.after_run(spec(tmp_path), "openai", "abc")
    assert [event.quota.used_pct for event in events] == [78.0, 57.0]


def test_codex_turn_failed_rate_limit(registry):
    line = json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
    assert kinds(registry["codex"].parse_line(line, "openai")) == ["rate_limited", "result"]


def test_opencode_stream(registry):
    events = replay(registry["opencode"], "opencode_tool.jsonl")
    assert events[0].kind == "session"
    assert "tool_call" in kinds(events) and "tool_result" in kinds(events)
    assert any(event.kind == "usage" and event.data["cost_usd"] for event in events)
    assert registry["opencode"].provider_account("openrouter/z-ai/glm", None) == "openrouter"
    assert registry["opencode"].provider_account("anthropic/claude", None) == "anthropic"


def test_pi_stream_success_and_failure(registry):
    ok = replay(registry["pi"], "pi_tool.jsonl")
    assert ok[0].kind == "session"
    assert "tool_call" in kinds(ok) and "tool_result" in kinds(ok)
    assert ok[-1].kind == "result" and ok[-1].data["success"]
    bad = replay(registry["pi"], "pi.jsonl")
    results = [event for event in bad if event.kind == "result"]
    assert results and not any(event.data["success"] for event in results)
    assert "error" in kinds(bad)


def test_pi_accounts_and_command(registry, tmp_path):
    pi = registry["pi"]
    assert pi.provider_account(None, "omlx") == "local"
    assert pi.provider_account("x", None) == "openrouter"
    argv = pi.build_command(spec(tmp_path, model="~z-ai/glm-flash-latest"))
    assert argv[argv.index("--provider") + 1] == "openrouter"


async def test_hermes_usage_report(registry, tmp_path):
    hermes = registry["hermes"]
    run = spec(tmp_path, artifacts_dir=tmp_path)
    argv = hermes.build_command(run)
    usage_path = Path(argv[argv.index("--usage-file") + 1])
    usage_path.write_text((FIXTURES / "hermes_usage.json").read_text())
    events = await hermes.after_run(run, "xai", None)
    assert kinds(events) == ["session", "usage", "result"]
    assert events[-1].data["success"]
    assert hermes.parse_line("OK", "xai")[0].kind == "text"
    assert hermes.provider_account(None, None) == "xai"


async def test_hermes_missing_report_is_an_error(registry, tmp_path):
    events = await registry["hermes"].after_run(spec(tmp_path, artifacts_dir=tmp_path), "xai", None)
    assert kinds(events) == ["error"]


def test_non_json_lines_are_kept_raw(registry):
    for name in ("claude", "codex", "opencode", "pi"):
        assert kinds(registry[name].parse_line("plain text", "a")) == ["raw"]
        assert registry[name].parse_line("   ", "a") == []


def test_limit_errors_carry_their_reset_time():
    from datetime import UTC, datetime, timedelta

    from swarm.adapters.base import error_event, reset_from_text

    now = datetime(2026, 11, 28, 8, tzinfo=UTC)
    agy = "Individual quota reached. Please upgrade your subscription. Resets in 1h1m5s."
    assert reset_from_text(agy, now) == now + timedelta(hours=1, minutes=1, seconds=5)
    assert reset_from_text("RESOURCE_EXHAUSTED: Resets in 30m25s", now) == now + timedelta(
        minutes=30, seconds=25
    )
    assert reset_from_text("rate limited, try again in 2 hours", now) == now + timedelta(hours=2)
    assert reset_from_text("usage limit reached", now) is None
    event = error_event(agy, "antigravity-gemini")
    assert event.kind == "rate_limited" and event.quota.resets_at is not None


def only_usage(events):
    [usage] = [event.usage for event in events if event.usage is not None]
    return usage


def test_claude_result_usage_is_normalized(registry):
    usage = only_usage(replay(registry["claude"], "claude.jsonl"))
    assert usage.source == "claude.result"
    assert (usage.input_tokens, usage.output_tokens) == (2, 4)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (9328, 19834)
    assert (usage.api_calls, usage.api_ms) == (1, 2539)
    assert usage.cost_usd == pytest.approx(0.1606256) and usage.cost_source == "reported"


def test_codex_turn_usage_takes_cache_out_of_input(registry):
    usage = only_usage(replay(registry["codex"], "codex.jsonl"))
    # Codex's input_tokens includes the cached part, so uncached input is 22120 - 15232.
    assert usage.source == "codex.turn"
    assert (usage.input_tokens, usage.cache_read_tokens) == (6888, 15232)
    assert (usage.output_tokens, usage.cache_write_tokens) == (5, 0)
    assert usage.cost_usd is None and usage.cost_source == "unknown"


def test_grok_inherits_claude_usage(registry):
    usage = only_usage(replay(registry["grok"], "grok_messages.jsonl"))
    assert usage.source == "grok.result" and usage.cost_source == "reported"
    assert usage.cache_read_tokens == 46080 and usage.api_ms == 2762


def test_opencode_and_pi_usage_is_per_model_call(registry):
    steps = [e.usage for e in replay(registry["opencode"], "opencode_tool.jsonl") if e.usage]
    assert len(steps) == 2 and all(step.api_calls == 1 for step in steps)
    assert sum(step.cache_read_tokens for step in steps) == 16384
    messages = [e.usage for e in replay(registry["pi"], "pi_tool.jsonl") if e.usage]
    assert len(messages) == 2 and messages[0].input_tokens == 7507
    # Errored messages that never reached a model carry no tokens, so they are no call.
    errored = [e.usage for e in replay(registry["pi"], "pi.jsonl") if e.usage]
    assert errored and all(usage.api_calls == 0 for usage in errored)


async def test_hermes_usage_report_is_normalized(registry, tmp_path):
    hermes = registry["hermes"]
    run = spec(tmp_path, artifacts_dir=tmp_path)
    argv = hermes.build_command(run)
    usage_path = Path(argv[argv.index("--usage-file") + 1])
    usage_path.write_text((FIXTURES / "hermes_usage.json").read_text())
    usage = only_usage(await hermes.after_run(run, "xai", None))
    # input_tokens (41214) includes the 20992 cache reads, so 20222 is uncached.
    assert usage.source == "hermes.file" and usage.input_tokens == 20222
    assert (usage.cache_read_tokens, usage.output_tokens, usage.reasoning_tokens) == (20992, 65, 42)
    assert (usage.api_calls, usage.cost_usd, usage.cost_source) == (2, None, "unknown")


def test_run_usage_sums_and_keeps_unknown_cost_unknown(registry):
    from swarm.adapters.base import RunUsage

    reported = RunUsage("claude.result", input_tokens=2, cost_usd=0.5, cost_source="reported")
    unknown = RunUsage("codex.turn", input_tokens=3)
    total = reported + unknown
    assert (total.input_tokens, total.cost_usd, total.cost_source) == (5, 0.5, "reported")
    assert total.source == "claude.result+codex.turn"
    assert (unknown + unknown).cost_usd is None


ISOLATION_FLAGS = {
    "claude": ["--strict-mcp-config", "--disable-slash-commands", "--setting-sources"],
    "grok": ["--no-memory", "--disable-web-search"],
    "codex": ["--ignore-user-config"],
    "pi": ["--no-mcp", "--no-extensions", "--no-skills"],
    "hermes": ["-t"],
    "agy": ["--disable-slash-commands"],
}


@pytest.mark.parametrize("harness", sorted(ISOLATION_FLAGS))
def test_isolation_flags_are_on_by_default_and_can_be_turned_off(registry, tmp_path, harness):
    adapter = registry[harness]
    for resume in (None, "sess-1"):
        argv = adapter.build_command(spec(tmp_path, resume_session=resume, model="m"))
        assert set(ISOLATION_FLAGS[harness]) <= set(argv)
        plain = adapter.build_command(
            spec(tmp_path, resume_session=resume, model="m", isolate=False)
        )
        assert not set(ISOLATION_FLAGS[harness]) & set(plain)
        assert FULL_AUTO_FLAGS[harness] in plain


def test_claude_isolation_blocks_subagents_but_not_oauth(registry, tmp_path):
    argv = registry["claude"].build_command(spec(tmp_path))
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert denied[:2] == ["Agent", "Task"]
    assert "--exclude-dynamic-system-prompt-sections" in argv
    assert "--bare" not in argv  # --bare refuses subscription OAuth
    assert argv[2] == "do it"


def test_claude_isolation_keeps_only_the_worktrees_own_settings(registry, tmp_path):
    argv = registry["claude"].build_command(spec(tmp_path))
    assert argv[argv.index("--setting-sources") + 1] == "project,local"
    assert argv[argv.index("--settings") + 1].startswith('{"claudeMdExcludes": [')
    plain = registry["claude"].build_command(spec(tmp_path, isolate=False))
    assert "--setting-sources" not in plain and "--settings" not in plain
    assert registry["claude"].env(spec(tmp_path, isolate=False), None) == {}


def test_claude_isolation_excludes_home_and_ancestor_claude_md_only(tmp_path, monkeypatch):
    from swarm.adapters import claude as claude_module

    home = tmp_path / "home"
    worktree = home / "swarm-data" / "worktrees" / "proj" / "t_1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(claude_module.Path, "home", staticmethod(lambda: home))
    excluded = claude_module.ancestor_claude_mds(worktree)
    assert str(home / "CLAUDE.md") in excluded
    assert str(home / ".claude" / "CLAUDE.md") in excluded
    assert str(home / "swarm-data" / "CLAUDE.md") in excluded
    # The repo's own CLAUDE.md/AGENTS.md live inside the worktree and must keep loading.
    assert not any(path.startswith(str(worktree) + "/") for path in excluded)
    assert str(worktree / "CLAUDE.md") not in excluded


def test_claude_isolation_settings_json_is_passed_as_one_argv_item(registry, tmp_path):
    argv = registry["claude"].build_command(spec(tmp_path))
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert set(settings) == {"claudeMdExcludes"}
    assert all(
        path.endswith("CLAUDE.md") or path.endswith("CLAUDE.local.md")
        for path in settings["claudeMdExcludes"]
    )


def test_researchers_keep_web_search(registry, tmp_path):
    grok = registry["grok"].build_command(spec(tmp_path, web_search=True))
    assert "--no-memory" in grok and "--disable-web-search" not in grok
    hermes = registry["hermes"].build_command(spec(tmp_path, web_search=True))
    assert "web" in hermes[hermes.index("-t") + 1].split(",")
    worker = registry["hermes"].build_command(spec(tmp_path))
    assert "web" not in worker[worker.index("-t") + 1].split(",")
    codex = registry["codex"].build_command(spec(tmp_path, web_search=True))
    assert 'web_search="live"' in codex


def test_codex_isolation_keeps_the_users_model_defaults(tmp_path):
    from swarm.adapters.codex import CodexAdapter

    (tmp_path / "config.toml").write_text(
        'model = "gpt-x"\nmodel_reasoning_effort = "medium"\nhooks = true\n'
        "[mcp_servers.aws]\ncommand = 'x'\n"
    )
    adapter = CodexAdapter(tmp_path / "sessions")
    argv = adapter.build_command(spec(tmp_path))
    assert argv[argv.index("--ignore-user-config") :][:5] == [
        "--ignore-user-config",
        "-c",
        'model="gpt-x"',
        "-c",
        'model_reasoning_effort="medium"',
    ]
    assert "hooks=true" not in argv and argv[-1] == "be good\n\n---\n\ndo it"
    # An explicit role model wins over the user's default.
    explicit = adapter.build_command(spec(tmp_path, model="gpt-y"))
    assert 'model="gpt-x"' not in explicit and explicit[explicit.index("-m") + 1] == "gpt-y"
    resumed = adapter.build_command(spec(tmp_path, resume_session="t1"))
    assert resumed[:4] == ["codex", "exec", "resume", "t1"] and "--ignore-user-config" in resumed


def test_codex_without_a_config_file_still_isolates(tmp_path):
    from swarm.adapters.codex import CodexAdapter

    argv = CodexAdapter(tmp_path / "sessions").build_command(spec(tmp_path))
    assert "--ignore-user-config" in argv and "-c" not in argv


@pytest.mark.parametrize(
    ("harness", "flag", "value"),
    [
        ("claude", "--effort", "low"),
        ("grok", "--reasoning-effort", "high"),
    ],
)
def test_effort_flag_is_passed_when_set(registry, tmp_path, harness, flag, value):
    argv = registry[harness].build_command(spec(tmp_path, effort=value))
    assert argv[argv.index(flag) + 1] == value
    # Effort is not isolation: it applies even with the user's config left alone.
    plain = registry[harness].build_command(spec(tmp_path, effort=value, isolate=False))
    assert plain[plain.index(flag) + 1] == value


@pytest.mark.parametrize("harness", ["claude", "grok", "codex"])
def test_no_effort_flag_leaves_the_cli_default(registry, tmp_path, harness):
    argv = registry[harness].build_command(spec(tmp_path))
    assert "--effort" not in argv and "--reasoning-effort" not in argv
    assert not any("model_reasoning_effort" in part for part in argv)


def test_codex_effort_overrides_the_users_default(tmp_path):
    from swarm.adapters.codex import CodexAdapter

    (tmp_path / "config.toml").write_text('model_reasoning_effort = "medium"\n')
    adapter = CodexAdapter(tmp_path / "sessions")
    argv = adapter.build_command(spec(tmp_path, effort="low"))
    efforts = [
        argv[i + 1] for i, part in enumerate(argv) if part == "-c" and "reasoning" in argv[i + 1]
    ]
    assert efforts == ['model_reasoning_effort="low"']
    resumed = adapter.build_command(spec(tmp_path, resume_session="t1", effort="high"))
    assert 'model_reasoning_effort="high"' in resumed and resumed[:3] == ["codex", "exec", "resume"]


def test_codex_effort_without_isolation_still_applies(tmp_path):
    from swarm.adapters.codex import CodexAdapter

    argv = CodexAdapter(tmp_path / "sessions").build_command(
        spec(tmp_path, effort="medium", isolate=False)
    )
    assert 'model_reasoning_effort="medium"' in argv


def test_tier_effort_mapping_and_chief_verifier_floor():
    from swarm.spec import RoleKind, effort_for

    assert [
        effort_for(t, RoleKind.WORKER) for t in ("cheap", "standard", "strong", "frontier")
    ] == [
        "low",
        "low",
        "medium",
        "high",
    ]
    # Chiefs and verifiers judge other work, so they keep at least medium.
    assert effort_for("cheap", RoleKind.CHIEF) == "medium"
    assert effort_for("standard", RoleKind.VERIFIER) == "medium"
    assert effort_for("frontier", RoleKind.VERIFIER) == "high"
    # An explicit override wins over both the tier and the floor.
    assert effort_for("frontier", RoleKind.WORKER, "xhigh") == "xhigh"
    assert effort_for("cheap", RoleKind.VERIFIER, "low") == "low"


def test_role_and_chief_effort_are_validated_from_yaml():
    from pydantic import ValidationError

    from swarm.spec import ChiefSpec, RoleSpec

    assert RoleSpec(name="qa", harness="claude", tier="cheap", effort="high").effort == "high"
    assert RoleSpec(name="qa", harness="claude").effort is None
    assert ChiefSpec(harness="claude", effort="medium").effort == "medium"
    with pytest.raises(ValidationError):
        RoleSpec(name="qa", harness="claude", effort="ludicrous")
    with pytest.raises(ValidationError):
        ChiefSpec(harness="claude", effort="ludicrous")


@pytest.mark.parametrize("harness", ["grok"])
def test_nested_subagents_are_off_even_without_isolation(registry, tmp_path, harness):
    adapter = registry[harness]
    flags = ["--no-subagents"]
    for isolate in (True, False):
        argv = adapter.build_command(spec(tmp_path, isolate=isolate))
        assert argv[argv.index(flags[0]) : argv.index(flags[0]) + len(flags)] == flags
    allowed = adapter.build_command(spec(tmp_path, subagents=True))
    assert flags[0] not in allowed


def test_claude_subagents_are_off_even_without_isolation(registry, tmp_path):
    claude = registry["claude"]
    for isolate in (True, False):
        argv = claude.build_command(spec(tmp_path, isolate=isolate, subagents=False))
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        assert {"Agent", "Task"} <= set(denied)
    allowed = claude.build_command(spec(tmp_path, subagents=True, isolate=False))
    assert "--disallowedTools" not in allowed


def denied_claude_tools(argv):
    return argv[argv.index("--disallowedTools") + 1].split(",")


def test_claude_isolated_runs_drop_unused_builtin_tools(registry, tmp_path):
    from swarm.adapters.claude import ISOLATED_DISALLOWED_TOOLS

    argv = registry["claude"].build_command(spec(tmp_path))
    denied = denied_claude_tools(argv)
    assert set(ISOLATED_DISALLOWED_TOOLS) <= set(denied)
    kept = {"Bash", "Read", "Edit", "Write"}
    assert not kept & set(denied)
    assert len(denied) == len(set(denied))


def test_claude_isolated_runs_drop_glob_grep_todo(registry, tmp_path):
    denied = denied_claude_tools(registry["claude"].build_command(spec(tmp_path)))
    assert {"Glob", "Grep", "TodoWrite"} <= set(denied)


def test_chief_and_verifier_get_narrow_builtin_sets(registry, tmp_path):
    from swarm.adapters.claude import ROLE_TOOLS, role_disallowed
    from swarm.dispatcher import Dispatcher
    from swarm.spec import Policy

    claude = registry["claude"]
    chief = Dispatcher.harness_limits(Policy(), review=False, role_tools=ROLE_TOOLS["chief"])
    denied = denied_claude_tools(claude.build_command(spec(tmp_path, **chief)))
    assert not {"Bash"} & set(denied)
    assert {"Read", "Edit", "Write", "Glob", "Grep", "TodoWrite"} <= set(denied)

    verify = Dispatcher.harness_limits(Policy(), review=True, role_tools=ROLE_TOOLS["verify"])
    denied = denied_claude_tools(claude.build_command(spec(tmp_path, **verify)))
    assert not {"Bash", "Read"} & set(denied)
    assert {"Edit", "Write", "Glob", "Grep", "TodoWrite"} <= set(denied)

    # A custom Policy list still gets the role's extra cuts layered on top.
    custom = role_disallowed(("Bash", "Read"), ["Monitor"])
    assert custom[0] == "Monitor" and {"Edit", "Write"} <= set(custom)
    assert "Read" not in custom and "Bash" not in custom


def test_worker_limits_unchanged_by_role_wiring(registry, tmp_path):
    from swarm.dispatcher import Dispatcher
    from swarm.spec import Policy

    assert Dispatcher.harness_limits(Policy(), review=False)["claude_disallowed"] is None


def test_claude_researchers_keep_web_tools(registry, tmp_path):
    denied = denied_claude_tools(registry["claude"].build_command(spec(tmp_path, web_search=True)))
    assert not {"WebSearch", "WebFetch"} & set(denied)
    assert "NotebookEdit" in denied


def test_claude_disallowed_list_is_overridable(registry, tmp_path):
    claude = registry["claude"]
    custom = claude.build_command(spec(tmp_path, claude_disallowed=["Monitor"]))
    assert denied_claude_tools(custom) == ["Agent", "Task", "Monitor"]
    off = claude.build_command(spec(tmp_path, claude_disallowed=[]))
    assert denied_claude_tools(off) == ["Agent", "Task"]


def test_claude_non_isolated_runs_keep_builtin_tools(registry, tmp_path):
    argv = registry["claude"].build_command(spec(tmp_path, isolate=False))
    assert denied_claude_tools(argv) == ["Agent", "Task"]


def test_claude_autocompact_flag_and_off_switch(registry, tmp_path):
    claude = registry["claude"]
    worker = spec(tmp_path, autocompact="auto")
    argv = claude.build_command(worker)
    assert argv[argv.index("--autocompact") + 1] == "auto"
    assert claude.env(worker, None) == {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    review = claude.build_command(spec(tmp_path, autocompact="1000000", resume_session="s"))
    assert review[review.index("--autocompact") + 1] == "1000000"
    off = spec(tmp_path, autocompact="off")
    assert "--autocompact" not in claude.build_command(off)
    assert claude.env(off, None) == {
        "DISABLE_AUTO_COMPACT": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }
    assert "--autocompact" not in claude.build_command(spec(tmp_path))


def test_claude_chief_keeps_auto_memory(registry, tmp_path):
    claude = registry["claude"]
    chief = spec(tmp_path, keep_memory=True, bash_output_max_chars=8000)
    assert claude.env(chief, None) == {"BASH_MAX_OUTPUT_LENGTH": "8000"}
    # The chief still drops the user's and ancestors' CLAUDE.md, the same as any isolated run.
    argv = claude.build_command(chief)
    assert "--setting-sources" in argv
    assert "claudeMdExcludes" in argv[argv.index("--settings") + 1]


def test_claude_worker_and_verify_disable_auto_memory(registry, tmp_path):
    claude = registry["claude"]
    # Workers and verifiers use the default (keep_memory=False); the env var is set for both.
    worker = spec(tmp_path)
    verify = spec(tmp_path, resume_session="s", autocompact="1000000")
    for run in (worker, verify):
        assert run.keep_memory is False
        assert claude.env(run, None)["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    # keep_memory only applies to isolated runs; a non-isolated run never sets the var.
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" not in claude.env(
        spec(tmp_path, isolate=False, keep_memory=True), None
    )


def test_claude_bash_output_cap_env(registry, tmp_path):
    claude = registry["claude"]
    capped = spec(tmp_path, bash_output_max_chars=8000)
    assert claude.env(capped, None) == {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "BASH_MAX_OUTPUT_LENGTH": "8000",
    }
    # Runs that keep the user's own settings keep the CLI default.
    assert claude.env(spec(tmp_path, isolate=False, bash_output_max_chars=8000), None) == {}
    # Specs written before the field existed (default None) and 0 leave the CLI default alone.
    assert "BASH_MAX_OUTPUT_LENGTH" not in claude.env(spec(tmp_path), None)
    assert "BASH_MAX_OUTPUT_LENGTH" not in claude.env(spec(tmp_path, bash_output_max_chars=0), None)
    # The cap is an env var, so it never reaches argv.
    assert not any("BASH_MAX" in arg for arg in claude.build_command(capped))


def test_bash_output_cap_codex_token_limit(registry, tmp_path):
    codex = registry["codex"]
    argv = codex.build_command(spec(tmp_path, bash_output_max_chars=8000))
    assert "tool_output_token_limit=2000" in argv
    assert "tool_output_token_limit" not in " ".join(codex.build_command(spec(tmp_path)))
    off = codex.build_command(spec(tmp_path, isolate=False, bash_output_max_chars=8000))
    assert "tool_output_token_limit" not in " ".join(off)


def test_bash_output_cap_policy_default_and_validation():
    from pydantic import ValidationError

    from swarm.spec import Policy

    assert Policy().bash_output_max_chars == 8000
    assert Policy(bash_output_max_chars=0).bash_output_max_chars == 0
    for bad in (-1, 128_001):
        with pytest.raises(ValidationError):
            Policy(bash_output_max_chars=bad)


def test_grok_max_turns_and_no_claude_only_flags(registry, tmp_path):
    grok = registry["grok"]
    run = spec(tmp_path, max_turns=60, autocompact="off", resume_session="s1")
    argv = grok.build_command(run)
    assert argv[argv.index("--max-turns") + 1] == "60"
    assert "--autocompact" not in argv and grok.env(run, None) == {}
    assert "--max-turns" not in grok.build_command(spec(tmp_path))
    # Only grok has a turn cap flag; the others ignore it.
    assert "--max-turns" not in registry["claude"].build_command(spec(tmp_path, max_turns=60))


def test_token_guard_policy_defaults_and_validation():
    from pydantic import ValidationError

    from swarm.dispatcher import Dispatcher
    from swarm.spec import Policy

    policy = Policy()
    assert (policy.autocompact, policy.review_autocompact) == ("100000", "100000")
    assert policy.max_agent_turns == 60 and policy.allow_subagents is False
    assert Dispatcher.harness_limits(policy, review=False) == {
        "autocompact": "100000",
        "max_turns": 60,
        "subagents": False,
        "claude_disallowed": None,
        "bash_output_max_chars": 8000,
    }
    assert Dispatcher.harness_limits(policy, review=True)["autocompact"] == "100000"
    custom = Policy(
        autocompact=250_000, review_autocompact="Default", max_agent_turns=0, allow_subagents=True
    )
    assert custom.autocompact == "250000" and custom.autocompact_for(review=True) is None
    assert Dispatcher.harness_limits(custom, review=False) == {
        "autocompact": "250000",
        "max_turns": None,
        "subagents": True,
        "claude_disallowed": None,
        "bash_output_max_chars": 8000,
    }
    assert Policy(review_autocompact="off").autocompact_for(review=True) == "off"
    for bad in (50_000, "sometimes", True, "-1"):
        with pytest.raises(ValidationError):
            Policy(autocompact=bad)
    with pytest.raises(ValidationError):
        Policy(max_agent_turns=-1)


@pytest.mark.parametrize(
    ("kind", "review", "window"),
    [("worker", False, "100000"), ("verifier", True, "100000")],
)
def test_claude_argv_per_role(registry, tmp_path, kind, review, window):
    from swarm.dispatcher import Dispatcher
    from swarm.spec import Policy

    limits = Dispatcher.harness_limits(Policy(), review=review)
    argv = registry["claude"].build_command(spec(tmp_path, **limits))
    assert argv[argv.index("--autocompact") + 1] == window, kind
    grok = registry["grok"].build_command(spec(tmp_path, **limits))
    assert grok[grok.index("--max-turns") + 1] == "60" and "--no-subagents" in grok

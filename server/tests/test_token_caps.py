# ABOUTME: Tests for the caps on text one agent hands to another (dependency summaries, messages,
# ABOUTME: checkpoints, git progress) and for the worker preamble that no longer lists status.
from datetime import UTC, datetime, timedelta
from pathlib import Path

from swarm import gitops, prompts
from swarm.spec import ProjectSpec

SPEC_YAML = """
project: demo
repo: /tmp/demo-repo
goal: build a thing
chief: {harness: claude, model: opus, fallback: ["codex", "hermes:grok-4.6"]}
roles:
  - {name: builder, kind: worker, count: 1, harness: claude, model: sonnet}
  - {name: verify, kind: verifier, count: 1, harness: codex, model: gpt}
"""

TASK = {"id": "t_9", "title": "T", "description": "D", "review_notes": None}


BASE_TIME = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)


def dependency(ordinal: int, summary: str) -> dict:
    return {
        "id": f"t_{ordinal}",
        "title": f"Step {ordinal}",
        "summary": summary,
        "updated_at": BASE_TIME + timedelta(minutes=ordinal),
    }


def test_dependencies_sort_by_time_not_by_text():
    # Zero microseconds drop out of str(datetime), so text order can disagree with time order.
    older = {"id": "t_old", "title": "Old", "summary": "old", "updated_at": BASE_TIME}
    newer = {
        "id": "t_new",
        "title": "New",
        "summary": "new",
        "updated_at": BASE_TIME + timedelta(microseconds=500_000),
    }
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    dependencies = [newer, older] + [dependency(i, "x") for i in range(1, 3)]
    prompt = prompts.task_prompt(
        TASK, "/wt", "b", "main", [], None, False, dependencies, agent_id="a", goal=spec.goal
    )
    # Three most recent: t_new, then the two fresh ones; t_old is named as omitted.
    assert "prerequisite task t_new " in prompt and "prerequisite task t_old " not in prompt
    assert "1 earlier prerequisite(s) not quoted: t_old" in prompt


def test_clip_leaves_short_text_and_names_the_cut():
    assert prompts.clip("short", 10, "see x") == "short"
    cut = prompts.clip("a" * 50, 10, "see x")
    assert cut.startswith("a" * 10)
    assert "truncated: 40 more characters; see x" in cut


def test_dependencies_quote_only_three_most_recent_and_cap_each():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    deps = [dependency(i, "x" * 3000) for i in range(1, 6)]
    prompt = prompts.task_prompt(
        TASK, "/wt", "b", "main", [], None, False, deps, agent_id="demo.builder-1", goal=spec.goal
    )
    quoted = [f"t_{i}" for i in (5, 4, 3)]
    for dep_id in quoted:
        assert f"prerequisite task {dep_id} " in prompt
    assert "prerequisite task t_2 " not in prompt and "prerequisite task t_1 " not in prompt
    assert "2 earlier prerequisite(s) not quoted: t_2, t_1" in prompt
    assert "stored on task t_5" in prompt
    # Each quoted summary is capped at 1500 characters, not the old 6000.
    assert "x" * 1500 in prompt and "x" * 1501 not in prompt


def test_dependency_with_no_older_prerequisites_names_none():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    prompt = prompts.task_prompt(
        TASK,
        "/wt",
        "b",
        "main",
        [],
        None,
        False,
        [dependency(1, "short")],
        agent_id="demo.builder-1",
        goal=spec.goal,
    )
    assert "not quoted" not in prompt and "short" in prompt


def test_message_bodies_are_capped_at_1000_with_a_pointer():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    long_body = "m" * 2500
    message = {"id": 42, "from_agent": "demo.chief-1", "body": long_body}
    prompt = prompts.task_prompt(
        TASK, "/wt", "b", "main", [message], None, True, agent_id="demo.builder-1", goal=spec.goal
    )
    assert "m" * 1000 in prompt and "m" * 1001 not in prompt
    assert "1500 more characters" in prompt and "message 42" in prompt


def test_short_message_passes_through_unchanged():
    assert prompts.message_body({"id": 1, "body": "hurry"}) == "hurry"


def test_handoff_checkpoint_is_capped_at_4000_with_a_pointer():
    checkpoint = {"id": 7, "task_id": "t_9", "source": "agent", "summary_md": "c" * 9000}
    briefing = prompts.handoff_briefing(
        [{"agent_id": "demo.builder-1", "harness": "claude", "model": "sonnet"}],
        checkpoint,
        [],
        "1 commit",
        None,
    )
    assert "c" * 4000 in briefing and "c" * 4001 not in briefing
    assert "5000 more characters" in briefing and "checkpoint 7" in briefing


def test_worst_case_synthesized_checkpoint_keeps_every_stat_path():
    # 20 commits with long subjects, 12 changed files, and five full-length messages.
    commits = "\n".join(f"{i:07x} {'subject words ' * 6}{i}" for i in range(20))
    stat_rows = "\n".join(
        f" server/swarm/module_{i:02d}_with_a_long_name.py | {i + 3} {'+' * (i + 3)}"
        for i in range(12)
    )
    progress = (
        f"Commits since main:\n{commits}\n... 0 older commits not shown\n\n"
        f"Diff stat:\n{stat_rows}\n 12 files changed, 300 insertions(+)"
    )
    texts = ["m" * 500] * 5
    checkpoint_text = prompts.synthesized_checkpoint(
        "failed", "rate limit", "claude:sonnet", progress, texts
    )
    checkpoint = {"id": 9, "task_id": "t_9", "source": "synthesized", "summary_md": checkpoint_text}
    briefing = prompts.handoff_briefing(
        [{"agent_id": "demo.builder-1", "harness": "claude", "model": "sonnet"}],
        checkpoint,
        [],
        None,
        "rate limit",
    )
    # The case must really exceed the cap, so the clip is exercised, and the clip must land in
    # the messages, not the progress block.
    assert len(checkpoint_text) > prompts.CHECKPOINT_CHARS
    assert "[... truncated" in briefing
    assert "module_11_with_a_long_name.py" in briefing
    assert "12 files changed, 300 insertions(+)" in briefing


def test_handoff_omits_git_progress_when_checkpoint_already_has_it():
    synthesized = {"id": 3, "source": "synthesized", "summary_md": "Run ended ... Commits"}
    briefing = prompts.handoff_briefing(
        [{"agent_id": "demo.builder-1", "harness": "claude", "model": "sonnet"}],
        synthesized,
        [],
        None,
        "rate limit",
    )
    assert "Git progress" not in briefing and "Run ended" in briefing
    with_progress = prompts.handoff_briefing(
        [{"agent_id": "demo.builder-1", "harness": "claude", "model": "sonnet"}],
        None,
        [],
        "1 commit",
        "rate limit",
    )
    assert "### Git progress\n1 commit" in with_progress


def test_worker_and_verifier_preamble_drop_status_but_chief_keeps_it():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    worker = prompts.role_instructions(spec, "builder", "worker")
    verifier = prompts.role_instructions(spec, "verify", "verifier")
    chief = prompts.role_instructions(spec, "chief", "chief")
    assert "swarmctl status" not in worker and "swarmctl status" not in verifier
    assert "swarmctl checkpoint" in worker and "swarmctl checkpoint" in verifier
    assert "swarmctl status" in chief


async def _git(repo: Path, *args: str) -> None:
    code, output = await gitops.run(["git", *args], repo)
    assert code == 0, output


async def test_progress_summary_caps_log_and_keeps_every_path(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    await _git(repo, "init", "-q", "-b", "main")
    (repo / "seed.txt").write_text("seed\n")
    await _git(repo, "add", "-A")
    await _git(repo, "commit", "-q", "-m", "seed")
    await _git(repo, "checkout", "-q", "-b", "feature")
    for ordinal in range(25):
        (repo / f"file_{ordinal:02d}.txt").write_text(f"{ordinal}\n")
        await _git(repo, "add", "-A")
        await _git(repo, "commit", "-q", "-m", f"commit {ordinal}")

    summary = await gitops.progress_summary(repo, "main")

    assert "commit 24" in summary and "commit 5" in summary
    assert "commit 4\n" not in summary and "commit 0" not in summary
    assert "5 older commits not shown" in summary
    # Every changed path stays visible in the stat, even past the log cap.
    for ordinal in range(25):
        assert f"file_{ordinal:02d}.txt" in summary

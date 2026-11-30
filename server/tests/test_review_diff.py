# ABOUTME: Tests that review prompts carry a capped diff (full stat, cut hunks marked) and that
# ABOUTME: reviews get two turns by default before a fresh reviewer takes over.
import os
import subprocess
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

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@localhost",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@localhost",
}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, env={**os.environ, **IDENTITY}
    )


def branch_with_files(tmp_path: Path, files: dict[str, str]) -> Path:
    """A repo on `main` plus a `feature` branch that adds `files` in one commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chore: base")
    git(repo, "checkout", "-q", "-b", "feature")
    for name, text in files.items():
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat: add files")
    return repo


async def test_short_diff_is_returned_whole_without_marker(tmp_path):
    repo = branch_with_files(tmp_path, {"calc.py": "def add(a, b):\n    return a + b\n"})
    diff = await gitops.diff_excerpt(repo, "main")
    assert "+    return a + b" in diff
    assert "truncated" not in diff


async def test_long_diff_keeps_first_lines_and_says_how_many_were_cut(tmp_path):
    body = "".join(f"line {i}\n" for i in range(1000))
    repo = branch_with_files(tmp_path, {"big.txt": body})
    diff = await gitops.diff_excerpt(repo, "main", max_lines=400)
    kept = diff.splitlines()
    assert kept[0].startswith("diff --git a/big.txt")
    assert kept[-1].startswith("[diff truncated: ") and kept[-1].endswith(" more lines not shown]")
    assert "+line 0" in diff
    assert "+line 990" not in diff
    # 400 diff lines plus the one marker line.
    assert len(kept) == 401


async def test_one_huge_line_is_clipped_by_characters_and_marked(tmp_path):
    repo = branch_with_files(tmp_path, {"min.js": "x" * 50_000 + "\n"})
    diff = await gitops.diff_excerpt(repo, "main", max_chars=1000)
    assert diff.endswith("more characters not shown]")
    assert len(diff) < 1200


async def test_many_long_lines_respect_the_character_cap_at_a_line_boundary(tmp_path):
    # 399 lines is under the line cap, so only the character cap can cut this diff.
    body = "".join("x" * 1000 + "\n" for _ in range(399))
    repo = branch_with_files(tmp_path, {"long.txt": body})
    excerpt = await gitops.diff_excerpt(repo, "main", max_chars=40_000)
    marker = excerpt.rsplit("\n", 1)[-1]
    assert marker.startswith("[diff truncated: ") and marker.endswith(" more characters not shown]")
    assert len(excerpt) <= 40_000 + len(marker) + 1
    content = [line for line in excerpt.splitlines() if line.startswith("+") and line[1] != "+"]
    assert content and all(line == "+" + "x" * 1000 for line in content)


async def test_both_caps_apply_and_both_cuts_are_marked(tmp_path):
    body = "".join("x" * 1000 + "\n" for _ in range(1000))
    repo = branch_with_files(tmp_path, {"many.txt": body})
    excerpt = await gitops.diff_excerpt(repo, "main", max_lines=400, max_chars=40_000)
    marker = excerpt.rsplit("\n", 1)[-1]
    assert marker.startswith("[diff truncated: ") and "more lines and " in marker
    assert marker.endswith(" more characters not shown]")
    assert len(excerpt) <= 40_000 + len(marker) + 1
    assert len([line for line in excerpt.splitlines() if line.startswith("+")]) < 400


async def test_missing_worktree_has_a_plain_placeholder(tmp_path):
    assert await gitops.diff_excerpt(tmp_path / "absent", "main") == "(no worktree yet)"


def review_text(diff: str, progress: str = "Diff stat:\n a/x | 1 +") -> str:
    original = {"id": "t_0000beef", "title": "Fix add()", "description": "D", "summary": "ok"}
    return prompts.review_prompt(
        original,
        "main",
        "swarm/t_0000beef",
        progress,
        diff,
        agent_id="verify-1",
        goal="build a thing",
    )


def test_review_prompt_embeds_capped_diff_and_full_stat_with_full_diff_only_when_cut():
    text = review_text("+return a + b", progress="Diff stat:\n src/every/path.py | 2 ++")
    assert "src/every/path.py" in text
    assert "+return a + b" in text
    assert "run `git diff main...HEAD -- <file>` for the cut part of a file" in text
    assert "Build and test, then record your verdict." in text
    assert 'swarmctl verdict approve --notes "..."' in text


def test_review_prompt_keeps_the_marker_from_the_excerpt():
    text = review_text("+a\n[diff truncated: 600 more lines not shown]")
    assert "[diff truncated: 600 more lines not shown]" in text


def test_small_diff_passes_through_the_prompt_unchanged():
    diff = "diff --git a/x b/x\n+one\n+two"
    assert prompts.cap_diff(diff, prompts.REVIEW_DIFF_PROMPT_CHARS, "main") == diff
    assert prompts.REVIEW_DIFF_PROMPT_CHARS == 6000
    assert "prompt cut" not in review_text(diff)


def test_large_diff_is_cut_at_a_whole_line_under_the_cap_with_a_pointer():
    lines = [f"+line {i:05d} " + "x" * 80 for i in range(2000)]
    diff = "\n".join(lines)
    text = review_text(diff)
    kept = prompts.cap_diff(diff, 6000, "main")
    body, note = kept.rsplit("\n", 1)
    assert len(body) <= 6000
    assert body.splitlines() == lines[: len(body.splitlines())]  # whole lines only
    assert note.startswith("[prompt cut at 6000 characters: ")
    assert note.endswith(
        "more not shown. Run `git diff main...HEAD -- <file>` for the rest of a file.]"
    )
    assert "+line 00000" in text
    assert "+line 01999" not in text
    assert len(text) < len(review_text("")) + 6000 + len(note) + 10


def test_cut_diff_keeps_the_excerpt_marker_last():
    lines = "".join("+" + "y" * 99 + "\n" for _ in range(200))
    diff = lines + "[diff truncated: 900 more lines not shown]"
    kept = prompts.cap_diff(diff, 6000, "main")
    assert kept.splitlines()[-1] == "[diff truncated: 900 more lines not shown]"
    assert "[prompt cut at 6000 characters" in kept
    assert len(kept.splitlines()[0]) == 100


def test_diff_chars_is_configurable_per_prompt():
    diff = "\n".join("+" + "z" * 99 for _ in range(40))  # about 4 KB: under the default cap
    original = {"id": "t_0000beef", "title": "T", "description": "D", "summary": "ok"}
    kwargs = {"agent_id": "verify-1", "goal": "g"}
    default = prompts.review_prompt(original, "main", "b", "p", diff, **kwargs)
    tight = prompts.review_prompt(original, "main", "b", "p", diff, diff_chars=500, **kwargs)
    assert "prompt cut" not in default
    assert "[prompt cut at 500 characters" in tight
    assert len(tight) < len(default)


def test_reviews_get_two_turns_by_default():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    assert spec.policy.max_review_turns == 2

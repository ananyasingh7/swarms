# ABOUTME: Git plumbing for the swarm: project repo bootstrap, one worktree+branch per task,
# ABOUTME: WIP commits after each run, and the guarded merge/revert onto the base branch.
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "swarm",
    "GIT_AUTHOR_EMAIL": "swarm@localhost",
    "GIT_COMMITTER_NAME": "swarm",
    "GIT_COMMITTER_EMAIL": "swarm@localhost",
}


class GitError(RuntimeError):
    pass


async def run(
    argv: list[str], cwd: Path, timeout: float = 120.0, env: dict[str, str] | None = None
) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, **GIT_IDENTITY, **(env or {})},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        return 124, f"{argv[0]} timed out after {timeout:.0f}s"
    return process.returncode or 0, output.decode(errors="replace")


async def git(cwd: Path, *args: str, check: bool = True, timeout: float = 120.0) -> str:
    code, output = await run(["git", *args], cwd, timeout)
    if check and code != 0:
        raise GitError(f"git {' '.join(args)} failed ({code}): {output.strip()[:800]}")
    return output.strip()


async def ensure_repo(repo: Path, base: str) -> None:
    """Create the repo with an initial commit if it does not exist yet."""
    if not repo.exists():
        repo.mkdir(parents=True)
    if not (repo / ".git").exists():
        await git(repo, "init", "-q", "-b", base)
    has_commit = (await run(["git", "rev-parse", "--verify", "HEAD"], repo))[0] == 0
    if not has_commit:
        readme = repo / "README.md"
        if not readme.exists():
            readme.write_text(f"# {repo.name}\n")
        await git(repo, "add", "-A")
        await git(repo, "commit", "-q", "-m", "chore: initial commit")
    branches = await git(repo, "branch", "--list", base)
    if not branches:
        await git(repo, "branch", base)


async def ensure_worktree(repo: Path, path: Path, branch: str, base: str) -> None:
    if (path / ".git").exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    await git(repo, "worktree", "prune")
    exists = bool(await git(repo, "branch", "--list", branch))
    if exists:
        await git(repo, "worktree", "add", str(path), branch)
    else:
        await git(repo, "worktree", "add", "-b", branch, str(path), base)


async def remove_worktree(repo: Path, path: Path) -> None:
    if path.exists():
        await git(repo, "worktree", "remove", "--force", str(path), check=False)
    await git(repo, "worktree", "prune", check=False)


async def commit_all(path: Path, message: str) -> str | None:
    """Commit anything the agent left uncommitted. Returns the new sha, or None."""
    if not (path / ".git").exists():
        return None
    status = await git(path, "status", "--porcelain")
    if not status:
        return None
    await git(path, "add", "-A")
    await git(path, "commit", "-q", "--no-verify", "-m", message)
    return await git(path, "rev-parse", "HEAD")


async def head(path: Path) -> str | None:
    code, output = await run(["git", "rev-parse", "HEAD"], path)
    return output.strip() if code == 0 else None


# Newest commits shown in progress summaries; the total is always stated.
PROGRESS_LOG_COMMITS = 20
# Stat lines keep every changed path; only the bar graph is narrowed to keep lines short.
PROGRESS_STAT_WIDTH = 100


async def progress_summary(path: Path, base: str) -> str:
    """Commits and changed files on this branch since base, for handoff notes."""
    if not (path / ".git").exists():
        return "(no worktree yet)"
    total = await commits_ahead(path, base)
    log = await git(
        path, "log", "--oneline", f"-n{PROGRESS_LOG_COMMITS}", f"{base}..HEAD", check=False
    )
    if total > PROGRESS_LOG_COMMITS:
        log += f"\n... {total - PROGRESS_LOG_COMMITS} older commits not shown"
    stat = await git(
        path,
        "diff",
        f"--stat={PROGRESS_STAT_WIDTH}",
        "--stat-graph-width=10",
        f"{base}...HEAD",
        check=False,
    )
    dirty = await git(path, "status", "--short", check=False)
    parts = [f"Commits since {base}:\n{log or '(none)'}", f"Diff stat:\n{stat or '(none)'}"]
    if dirty:
        parts.append(f"Uncommitted:\n{dirty}")
    return "\n\n".join(parts)


# Diff lines a review prompt carries. The full stat in the progress summary still lists every path.
REVIEW_DIFF_LINES = 400
REVIEW_DIFF_CHARS = 40_000


async def diff_excerpt(
    path: Path, base: str, max_lines: int = REVIEW_DIFF_LINES, max_chars: int = REVIEW_DIFF_CHARS
) -> str:
    """The start of `base...HEAD` as a unified diff, cut at whole lines and marked when cut."""
    if not (path / ".git").exists():
        return "(no worktree yet)"
    diff = await git(path, "diff", "--no-color", "--no-ext-diff", f"{base}...HEAD", check=False)
    if not diff:
        return "(empty diff)"
    lines = diff.splitlines()
    by_lines = "\n".join(lines[:max_lines])
    kept = by_lines
    if len(kept) > max_chars:
        # Cut at the last whole line that fits; a single line longer than the cap is cut hard.
        line_end = kept.rfind("\n", 0, max_chars + 1)
        kept = kept[:line_end] if line_end > 0 else kept[:max_chars]
    notes = []
    if len(lines) > max_lines:
        notes.append(f"{len(lines) - max_lines} more lines")
    if len(kept) < len(by_lines):
        notes.append(f"{len(by_lines) - len(kept)} more characters")
    if not notes:
        return kept
    return f"{kept}\n[diff truncated: {' and '.join(notes)} not shown]"


async def commits_ahead(path: Path, base: str) -> int:
    output = await git(path, "rev-list", "--count", f"{base}..HEAD", check=False)
    try:
        return int(output)
    except ValueError:
        return 0


@dataclass(frozen=True)
class MergeResult:
    ok: bool
    sha: str | None
    notes: str
    deferred: bool = False


async def _advance_base(repo: Path, base: str, old: str, new: str) -> MergeResult | None:
    """Move base from old to new. Returns a failure result, or None on success."""
    checked_out = await git(repo, "symbolic-ref", "-q", "HEAD", check=False)
    if checked_out == f"refs/heads/{base}":
        if await git(repo, "status", "--porcelain", "--untracked-files=no"):
            return MergeResult(
                False, None, f"{repo} has uncommitted changes on {base}", deferred=True
            )
        code, output = await run(["git", "merge", "--ff-only", "-q", new], repo)
        if code != 0:
            return MergeResult(False, None, f"fast-forward of {base} failed: {output[:500]}")
        return None
    code, output = await run(["git", "update-ref", f"refs/heads/{base}", new, old], repo)
    if code != 0:
        return MergeResult(False, None, f"{base} moved during merge: {output[:500]}")
    return None


# Output kept per setup command; the tail is where errors are.
SETUP_OUTPUT_CHARS = 2000


@dataclass(frozen=True)
class SetupStep:
    command: str
    ok: bool
    output: str


async def run_setup(path: Path, commands: list[str], timeout: float) -> list[SetupStep]:
    """Run setup commands in order in a fresh worktree. Stops at the first failure: later steps
    usually depend on it, and the failed step's output says why."""
    steps: list[SetupStep] = []
    for command in commands:
        code, output = await run(["/bin/zsh", "-lc", command], path, timeout)
        steps.append(SetupStep(command, code == 0, output[-SETUP_OUTPUT_CHARS:]))
        if code != 0:
            break
    return steps


async def run_checks(path: Path, checks: list[str], timeout: float = 900.0) -> tuple[bool, str]:
    for command in checks:
        code, output = await run(["/bin/zsh", "-lc", command], path, timeout)
        if code != 0:
            return False, f"check `{command}` failed ({code}):\n{output[-3000:]}"
    return True, "all checks passed" if checks else "no checks configured"


async def merge_branch(
    repo: Path, worktree: Path, branch: str, base: str, title: str, tag: str, checks: list[str]
) -> MergeResult:
    await commit_all(worktree, f"wip(swarm): final changes for {title}")
    if await commits_ahead(worktree, base) == 0:
        return MergeResult(True, None, "nothing to merge")
    base_sha = await git(repo, "rev-parse", base)
    code, output = await run(["git", "merge", "--no-edit", "-q", base], worktree)
    if code != 0:
        await git(worktree, "merge", "--abort", check=False)
        return MergeResult(False, None, f"conflicts merging {base} into {branch}:\n{output[:2000]}")
    passed, notes = await run_checks(worktree, checks)
    if not passed:
        return MergeResult(False, None, notes)
    await git(worktree, "checkout", "-q", "--detach", base_sha)
    try:
        await git(worktree, "merge", "--no-ff", "-q", "-m", f"merge(swarm): {title}", branch)
        merge_sha = await git(worktree, "rev-parse", "HEAD")
    finally:
        await git(worktree, "checkout", "-q", branch, check=False)
    failure = await _advance_base(repo, base, base_sha, merge_sha)
    if failure:
        return failure
    await git(repo, "tag", "-f", tag, merge_sha)
    return MergeResult(True, merge_sha, notes)


async def revert_merge(repo: Path, scratch: Path, base: str, merge_sha: str) -> MergeResult:
    base_sha = await git(repo, "rev-parse", base)
    await remove_worktree(repo, scratch)
    await git(repo, "worktree", "add", "--detach", str(scratch), base_sha)
    try:
        code, output = await run(["git", "revert", "-m", "1", "--no-edit", merge_sha], scratch)
        if code != 0:
            return MergeResult(False, None, f"revert failed: {output[:1000]}")
        new_sha = await git(scratch, "rev-parse", "HEAD")
        failure = await _advance_base(repo, base, base_sha, new_sha)
        return failure or MergeResult(True, new_sha, "reverted")
    finally:
        await remove_worktree(repo, scratch)

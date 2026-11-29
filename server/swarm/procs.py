# ABOUTME: Finds and stops processes an agent left behind under a project's or task's folder,
# ABOUTME: including detached ones (nohup, setsid), and tells whether a quiet run is still busy.
from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from pathlib import Path

from swarm.gitops import run


def _under(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root + "/") for root in roots)


def parse_ps(output: str) -> dict[int, str]:
    rows: dict[int, str] = {}
    for line in output.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            rows[int(pid)] = command.strip()
    return rows


def parse_lsof_cwd(output: str) -> dict[int, str]:
    """`lsof -d cwd -Fpn` prints p<pid> then n<path> lines."""
    cwds: dict[int, str] = {}
    pid = None
    for line in output.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds


def left_behind(
    commands: dict[int, str], cwds: dict[int, str], roots: list[str], spare: set[int]
) -> list[int]:
    """Processes working in, or started from, one of the folders (by cwd or command line)."""
    found = {
        pid
        for pid, command in commands.items()
        if any(root + "/" in command or command.endswith(root) for root in roots)
    }
    found |= {pid for pid, cwd in cwds.items() if _under(cwd, roots)}
    return sorted(found - spare)


def descendants(tree: dict[int, tuple[int, float, str]], roots: list[int]) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _, _) in tree.items():
        children.setdefault(ppid, []).append(pid)
    found: set[int] = set()
    stack = [pid for pid in roots if pid]
    while stack:
        pid = stack.pop()
        if pid not in found:
            found.add(pid)
            stack.extend(children.get(pid, []))
    return found


async def reap(
    folders: list[Path], grace_seconds: float = 3.0, spare_runs: list[int] | None = None
) -> list[int]:
    """Stop everything running under these folders: SIGTERM, then SIGKILL after a grace period.
    Processes of runs still in progress (spare_runs: their pids) and their children are left
    alone: a reviewer works inside the folder of the work it reviews. Returns signalled pids."""
    roots = [str(folder.resolve()) for folder in folders if folder]
    if not roots:
        return []
    _, ps_out = await run(["ps", "-axo", "pid=,ppid=,%cpu=,command="], Path.home(), 15.0)
    _, lsof_out = await run(["lsof", "-d", "cwd", "-Fpn"], Path.home(), 30.0)
    tree = parse_ps_tree(ps_out)
    spare = {os.getpid(), os.getppid()} | descendants(tree, spare_runs or [])
    commands = {pid: row[2] for pid, row in tree.items()}
    pids = left_behind(commands, parse_lsof_cwd(lsof_out), roots, spare)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    if pids:
        await asyncio.sleep(grace_seconds)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return pids


def parse_ps_tree(output: str) -> dict[int, tuple[int, float, str]]:
    """`ps -axo pid=,ppid=,%cpu=,command=` -> {pid: (ppid, cpu, command)}."""
    rows: dict[int, tuple[int, float, str]] = {}
    for line in output.splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
            try:
                rows[int(parts[0])] = (
                    int(parts[1]),
                    float(parts[2]),
                    parts[3] if len(parts) > 3 else "",
                )
            except ValueError:
                continue
    return rows


def busy_cpu(
    tree: dict[int, tuple[int, float, str]],
    cwds: dict[int, str],
    root_pids: list[int],
    folders: list[str],
) -> float:
    """CPU (percent) used by a run's descendants plus anything working in its task folder
    (detached benchmarks and servers re-parent to launchd, so the folder finds them)."""
    found = descendants(tree, root_pids)
    commands = {pid: row[2] for pid, row in tree.items()}
    found |= set(left_behind(commands, cwds, folders, set())) if folders else set()
    return sum(tree[pid][1] for pid in found if pid in tree)


async def run_is_busy(root_pid: int | None, folder: Path | None, min_cpu: float = 5.0) -> bool:
    _, ps_out = await run(["ps", "-axo", "pid=,ppid=,%cpu=,command="], Path.home(), 15.0)
    cwds: dict[int, str] = {}
    roots = [str(folder.resolve())] if folder else []
    if roots:
        _, lsof_out = await run(["lsof", "-d", "cwd", "-Fpn"], Path.home(), 30.0)
        cwds = parse_lsof_cwd(lsof_out)
    return busy_cpu(parse_ps_tree(ps_out), cwds, [root_pid or 0], roots) >= min_cpu

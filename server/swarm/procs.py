# ABOUTME: Finds and stops processes an agent left behind under a project's or task's folder,
# ABOUTME: including detached ones (nohup, setsid) that escaped the run's process group.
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


async def reap(folders: list[Path], grace_seconds: float = 3.0) -> list[int]:
    """Stop everything running under these folders: SIGTERM, then SIGKILL after a grace period.
    Returns the pids that were signalled."""
    roots = [str(folder.resolve()) for folder in folders if folder]
    if not roots:
        return []
    _, ps_out = await run(["ps", "-axo", "pid=,command="], Path.home(), 15.0)
    _, lsof_out = await run(["lsof", "-d", "cwd", "-Fpn"], Path.home(), 30.0)
    spare = {os.getpid(), os.getppid()}
    pids = left_behind(parse_ps(ps_out), parse_lsof_cwd(lsof_out), roots, spare)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    if pids:
        await asyncio.sleep(grace_seconds)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return pids

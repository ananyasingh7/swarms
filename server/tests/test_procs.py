# ABOUTME: Tests for stopping processes agents leave behind: parsing ps/lsof output, matching by
# ABOUTME: folder, and a real detached process stopped when its project stops.
import asyncio
import os
import subprocess
import sys

import pytest

from swarm import procs

PS = "  10 /usr/bin/python run.py\n  11 /x/wt/demo/t_1/target/debug/lab bench\n  12 bash\n"
LSOF = "p12\nn/x/wt/demo/t_2\np13\nn/Users/me\n"


def test_parsing_and_matching_by_command_or_cwd():
    commands, cwds = procs.parse_ps(PS), procs.parse_lsof_cwd(LSOF)
    assert commands[11].startswith("/x/wt/demo/t_1") and cwds[12] == "/x/wt/demo/t_2"
    assert procs.left_behind(commands, cwds, ["/x/wt/demo"], set()) == [11, 12]
    assert procs.left_behind(commands, cwds, ["/x/wt/demo/t_1"], set()) == [11]
    assert procs.left_behind(commands, cwds, ["/x/wt/demo"], {11}) == [12]
    assert procs.left_behind(commands, cwds, ["/x/wt/dem"], set()) == []  # no prefix matches


@pytest.mark.postgres
async def test_stopping_a_project_stops_detached_processes(swarm):
    from tests.conftest import project_yaml

    await swarm.dispatcher.create_project(
        project_yaml(swarm.tmp / "repo", "  - {name: b, harness: fake, model: work, provider: a}\n")
    )
    folder = swarm.tmp / "worktrees" / "demo" / "t_bg"
    folder.mkdir(parents=True)
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    # Started outside the event loop's control on purpose: a detached process, like an agent's.
    outside = subprocess.Popen(sleeper)  # noqa: ASYNC220
    detached = subprocess.Popen(sleeper, cwd=folder, start_new_session=True)  # noqa: ASYNC220
    try:
        await swarm.dispatcher.set_status("demo", "stopped")
        await asyncio.sleep(0.2)
        assert detached.poll() is not None  # stopped
        assert outside.poll() is None  # untouched
        events = await swarm.store.list_events(project_id="demo", kinds=["processes_stopped"])
        assert events and events[0]["payload"]["count"] >= 1
    finally:
        for process in (outside, detached):
            if process.poll() is None:
                os.kill(process.pid, 9)

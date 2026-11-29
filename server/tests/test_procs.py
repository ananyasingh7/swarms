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


def test_busy_cpu_counts_descendants_and_detached_folder_processes():
    tree = procs.parse_ps_tree(
        "  1     0   0.0 launchd\n"
        " 50     1   0.2 claude -p work\n"  # the run's harness
        " 51    50   0.0 /bin/zsh -c sleep\n"
        " 52    51  30.0 cargo build\n"  # child of the run
        " 60     1 120.0 /x/wt/demo/t_1/llama-server -m model\n"  # detached, by command line
        " 61     1  40.0 python bench.py\n"  # detached, by working folder
        " 70     1  99.0 unrelated\n"
    )
    cwds = {61: "/x/wt/demo/t_1", 70: "/Users/me"}
    assert procs.busy_cpu(tree, cwds, [50], []) == 30.2
    assert procs.busy_cpu(tree, cwds, [50], ["/x/wt/demo/t_1"]) == 190.2
    assert procs.busy_cpu(tree, cwds, [999], []) == 0


async def test_run_is_busy_sees_a_detached_cpu_burner(tmp_path):
    folder = tmp_path / "t_busy"
    folder.mkdir()
    burner = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-c", "while True: pass"], cwd=folder, start_new_session=True
    )
    try:
        await asyncio.sleep(1.5)  # let ps see the CPU use
        assert await procs.run_is_busy(None, folder)
        assert not await procs.run_is_busy(None, tmp_path / "elsewhere")
    finally:
        os.kill(burner.pid, 9)


async def test_reap_spares_runs_still_in_progress(tmp_path):
    folder = tmp_path / "t_merged"
    folder.mkdir()
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    reviewer = subprocess.Popen(sleeper, cwd=folder, start_new_session=True)  # noqa: ASYNC220
    leftover = subprocess.Popen(sleeper, cwd=folder, start_new_session=True)  # noqa: ASYNC220
    try:
        stopped = await procs.reap([folder], grace_seconds=0.2, spare_runs=[reviewer.pid])
        await asyncio.sleep(0.2)
        assert leftover.pid in stopped and leftover.poll() is not None
        assert reviewer.pid not in stopped and reviewer.poll() is None
    finally:
        for process in (reviewer, leftover):
            if process.poll() is None:
                os.kill(process.pid, 9)

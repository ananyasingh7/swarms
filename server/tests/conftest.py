# ABOUTME: Shared fixtures: a clean swarm_test database, and a live control plane on a free
# ABOUTME: port so scripted fake agents can call swarmctl exactly like real ones.
import asyncio
import os
import socket
import sys
from pathlib import Path

import asyncpg
import pytest
import uvicorn

from swarm.adapters import build_registry
from swarm.alerts import Alerts
from swarm.api import Services, build_app
from swarm.dispatcher import Dispatcher
from swarm.events import EventBus
from swarm.quota import QuotaMonitor
from swarm.runner import Runner
from swarm.store.db import Store

# Parallel worktrees can point at their own database so their runs do not collide.
TEST_DSN = os.environ.get("SWARM_TEST_DSN", "postgresql://localhost/swarm_test")


@pytest.fixture
async def store():
    conn = await asyncpg.connect(TEST_DSN)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await conn.close()
    store = await Store.connect(TEST_DSN)
    yield store
    await store.close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def swarm(store, tmp_path):
    """A full control plane (no background loop; tests drive ticks) on a real port."""
    port = free_port()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "swarmctl"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m swarm.ctl "$@"\n')
    shim.chmod(0o755)
    bus = EventBus(store)
    quota = QuotaMonitor(store, tmp_path / "codex", None)
    runner = Runner(
        store,
        bus,
        quota,
        build_registry(tmp_path / "codex"),
        f"http://127.0.0.1:{port}",
        bin_dir,
        tmp_path / "runs",
        None,
        on_finish=None,
    )
    alerts = Alerts("")
    dispatcher = Dispatcher(store, bus, quota, runner, alerts, tmp_path / "worktrees", 0.1)
    svc = Services(store, bus, quota, dispatcher)
    app = build_app(svc, None)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    svc.tmp = tmp_path
    svc.port = port
    svc.alerts = alerts
    yield svc
    await runner.shutdown()
    server.should_exit = True
    await serving
    await quota.http.aclose()


async def drive(svc, until, timeout=30.0, step=0.2):
    """Tick the dispatcher until `until()` (async) is truthy."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        await svc.dispatcher.tick()
        if await until():
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(step)


def project_yaml(
    repo: Path,
    roles: str,
    chief: str = "{harness: fake, model: chief, provider: chief}",
    policy: str = "{}",
) -> str:
    return (
        f"project: demo\nrepo: {repo}\ngoal: build it\nchief: {chief}\n"
        f"roles:\n{roles}\npolicy: {policy}\n"
    )

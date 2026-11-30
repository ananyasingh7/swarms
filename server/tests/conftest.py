# ABOUTME: Shared fixtures: a clean per-checkout swarm_test_<hash> database, and a live control plane on a free
# ABOUTME: port so scripted fake agents can call swarmctl exactly like real ones.
import asyncio
import hashlib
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

SERVER_DIR = Path(__file__).resolve().parent.parent

# Fake agents and the swarmctl shim run as `python -m swarm...` from a task worktree. Without
# an absolute path here they import whatever checkout the venv's editable install points at
# (usually ~/swarm), so a branch's tests would drive another checkout's code.
os.environ["PYTHONPATH"] = os.pathsep.join(
    [str(SERVER_DIR), *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))]
)

# Each checkout gets its own database so concurrent workers never drop each other's tables.
# SWARM_TEST_DSN still overrides it.
CHECKOUT_TAG = hashlib.sha256(str(SERVER_DIR).encode()).hexdigest()[:10]
TEST_DB = f"swarm_test_{CHECKOUT_TAG}"
TEST_DSN = os.environ.get("SWARM_TEST_DSN", f"postgresql://localhost/{TEST_DB}")
ADMIN_DSN = "postgresql://localhost/postgres"


async def create_database_if_missing(name: str) -> None:
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await admin.execute(f'CREATE DATABASE "{name}"')
    except asyncpg.DuplicateDatabaseError:
        pass  # another process created it between the check and the create
    except asyncpg.UniqueViolationError:
        pass  # same race, reported through the catalog index
    finally:
        await admin.close()


@pytest.fixture
async def store():
    if "SWARM_TEST_DSN" not in os.environ:
        await create_database_if_missing(TEST_DB)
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

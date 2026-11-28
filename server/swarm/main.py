# ABOUTME: Wires the control plane together (store, bus, quota, runner, dispatcher, API) and
# ABOUTME: runs the background loops: dispatcher ticks and quota polling.
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import sys
from contextlib import asynccontextmanager

from fastapi.middleware.cors import CORSMiddleware

from swarm.adapters import build_registry
from swarm.alerts import Alerts
from swarm.api import Services, build_app
from swarm.auth import LOOPBACK_HOSTS, AccessPolicy, TailscaleWhois, make_auth_middleware
from swarm.catalog import refresh_agy_models, refresh_grok_models
from swarm.config import Settings
from swarm.dispatcher import Dispatcher
from swarm.events import EventBus
from swarm.quota import QuotaMonitor
from swarm.quota_gate import QuotaGate
from swarm.runner import Runner
from swarm.store.db import Store

logger = logging.getLogger(__name__)

# The running services, so a process-level shutdown signal can reach them.
_RUNNING: list[Services] = []


def begin_shutdown() -> None:
    for svc in _RUNNING:
        svc.bus.closing.set()


def install_swarmctl(settings: Settings) -> None:
    """Put a `swarmctl` shim on agents' PATH that runs this venv's client."""
    settings.bin_dir.mkdir(parents=True, exist_ok=True)
    shim = settings.bin_dir / "swarmctl"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m swarm.ctl "$@"\n')
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


async def build_services(settings: Settings) -> tuple[Services, list]:
    for path in (settings.data_dir, settings.worktrees_dir, settings.runs_dir):
        path.mkdir(parents=True, exist_ok=True)
    install_swarmctl(settings)
    store = await Store.connect(settings.database_url)
    bus = EventBus(store)
    openrouter_key = settings.resolved_openrouter_key()
    quota = QuotaMonitor(store, settings.codex_sessions_dir, openrouter_key)
    adapters = build_registry(settings.codex_sessions_dir)
    runner = Runner(
        store,
        bus,
        quota,
        adapters,
        f"http://127.0.0.1:{settings.port}",
        settings.bin_dir,
        settings.runs_dir,
        openrouter_key,
        on_finish=None,  # set by the dispatcher
    )
    dispatcher = Dispatcher(
        store,
        bus,
        quota,
        runner,
        Alerts(settings.alert_target),
        settings.worktrees_dir,
        settings.dispatch_interval_seconds,
    )
    dispatcher.gate = QuotaGate(store, quota, bus, adapters, settings.data_dir / "probes")
    return Services(store, bus, quota, dispatcher), [runner]


async def _poll_quota(quota: QuotaMonitor, every: float) -> None:
    while True:
        try:
            await quota.poll_once()
        except Exception:
            logger.exception("Quota poll failed")
        await asyncio.sleep(every)


def create_app(settings: Settings | None = None):
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app):
        svc, (runner,) = await build_services(settings)
        app.state.services = svc
        _RUNNING.append(svc)
        await svc.dispatcher.recover()
        loops = [
            asyncio.create_task(svc.dispatcher.loop()),
            asyncio.create_task(_poll_quota(svc.quota, settings.quota_poll_seconds)),
            asyncio.create_task(refresh_grok_models()),
            asyncio.create_task(refresh_agy_models()),
            asyncio.create_task(svc.dispatcher.gate.loop()),
        ]
        logger.info("Swarm control plane up (pid %s)", os.getpid())
        try:
            yield
        finally:
            begin_shutdown()
            _RUNNING.remove(svc)
            for loop in loops:
                loop.cancel()
            for loop in loops:
                with contextlib.suppress(asyncio.CancelledError):
                    await loop
            await runner.shutdown()
            await svc.quota.http.aclose()
            await svc.store.close()

    app = build_app(None, settings.web_dist, lifespan=lifespan)
    policy = AccessPolicy(
        frozenset(settings.allowed_tailscale_logins),
        frozenset(settings.cors_origins),
        TailscaleWhois(settings.tailscale_bin),
        LOOPBACK_HOSTS | frozenset(settings.allowed_hosts),
    )
    app.state.access_policy = policy  # WebSocket routes ask it themselves
    app.middleware("http")(make_auth_middleware(policy))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

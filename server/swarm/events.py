# ABOUTME: Event bus: every event is written to Postgres first (durable log), then fanned out
# ABOUTME: to live subscribers (SSE clients). Slow subscribers drop events, never block.
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from swarm.store.db import Store

logger = logging.getLogger(__name__)


def jsonable(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in row.items()
    }


class EventBus:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._subscribers: set[tuple[asyncio.Queue, str | None]] = set()
        # Set when the server begins shutting down, so long-lived SSE streams end promptly.
        self.closing = asyncio.Event()

    async def emit(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        row = await self.store.add_event(kind, payload or {}, project_id, run_id, agent_id, task_id)
        event = jsonable(row)
        for queue, project_filter in list(self._subscribers):
            if project_filter and project_filter != project_id:
                continue
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("Dropping event %s for a slow subscriber", row["id"])
        return event

    def subscribe(self, project_id: str | None = None) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subscribers.add((queue, project_id))
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers = {entry for entry in self._subscribers if entry[0] is not queue}

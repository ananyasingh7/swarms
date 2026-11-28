# ABOUTME: Human alerts through `hermes send` (Discord/Telegram/... as configured in Hermes).
# ABOUTME: Deduplicated per key so a flapping provider does not spam the channel.
from __future__ import annotations

import logging
import time

from swarm.gitops import run

logger = logging.getLogger(__name__)

_DEDUPE_SECONDS = 1800


class Alerts:
    def __init__(self, target: str, hermes_bin: str = "hermes") -> None:
        self.target = target
        self.hermes_bin = hermes_bin
        self._sent: dict[str, float] = {}
        self.history: list[str] = []

    async def send(self, key: str, message: str) -> bool:
        now = time.monotonic()
        if now - self._sent.get(key, -_DEDUPE_SECONDS * 2) < _DEDUPE_SECONDS:
            return False
        self._sent[key] = now
        self.history = (self.history + [message])[-100:]
        logger.info("Alert: %s", message)
        if not self.target:
            return False
        from pathlib import Path

        code, output = await run(
            [self.hermes_bin, "send", "-q", "-t", self.target, "-s", "swarm", message],
            Path.home(),
            timeout=30,
        )
        if code != 0:
            logger.warning("hermes send failed (%s): %s", code, output[:300])
            return False
        return True

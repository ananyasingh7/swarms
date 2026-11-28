# ABOUTME: Runs the control plane on loopback and, when Tailscale is up, on this Mac's
# ABOUTME: tailnet address too. Start with `python -m swarm.serve`.
import asyncio
import ipaddress
import json
import logging
import os
import socket
from pathlib import Path

import uvicorn

from swarm.config import Settings
from swarm.gitops import run
from swarm.main import begin_shutdown

logger = logging.getLogger(__name__)

_TAILSCALE_WAIT_SECONDS = 60.0
_TAILSCALE_POLL_SECONDS = 3.0


def parse_tailnet_ip(output: str) -> str | None:
    """Pick the IPv4 tailnet address from `tailscale ip -4` output."""
    for line in output.splitlines():
        candidate = line.strip()
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.version == 4 and not address.is_loopback:
            return candidate
    return None


async def find_tailnet_names(tailscale_bin: str) -> list[str]:
    """This Mac's MagicDNS names (full and short), from `tailscale status --json`."""
    return_code, output = await run([tailscale_bin, "status", "--json"], Path.home(), 10.0)
    if return_code != 0:
        return []
    try:
        dns_name = (json.loads(output).get("Self") or {}).get("DNSName") or ""
    except ValueError:
        return []
    full = dns_name.rstrip(".").lower()
    return [full, full.split(".")[0]] if full else []


async def find_tailnet_ip(tailscale_bin: str, wait_seconds: float) -> str | None:
    """Tailscale may come up after login; wait a little for it before giving up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        return_code, output = await run([tailscale_bin, "ip", "-4"], Path.home(), 10.0)
        tailnet_ip = parse_tailnet_ip(output) if return_code == 0 else None
        if tailnet_ip or loop.time() >= deadline:
            return tailnet_ip
        await asyncio.sleep(_TAILSCALE_POLL_SECONDS)


class SwarmServer(uvicorn.Server):
    """Ends live SSE streams as soon as a shutdown signal arrives; uvicorn otherwise waits
    for them to close before running the lifespan shutdown that stops agent runs."""

    def handle_exit(self, sig, frame) -> None:
        begin_shutdown()
        super().handle_exit(sig, frame)


def listening_socket(host: str, port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((host, port))
    listener.set_inheritable(True)
    return listener


async def main() -> None:
    settings = Settings()
    sockets = [listening_socket("127.0.0.1", settings.port)]
    if settings.listen_on_tailnet:
        tailnet_ip = await find_tailnet_ip(settings.tailscale_bin, _TAILSCALE_WAIT_SECONDS)
        if tailnet_ip:
            sockets.append(listening_socket(tailnet_ip, settings.port))
            # The app only answers to host names it knows (see auth.is_host_allowed).
            names = [tailnet_ip, *await find_tailnet_names(settings.tailscale_bin)]
            os.environ["SWARM_ALLOWED_HOSTS"] = json.dumps([*settings.allowed_hosts, *names])
        else:
            logger.warning("Tailscale address not found; serving on loopback only")

    config = uvicorn.Config(
        "swarm.main:create_app",
        factory=True,
        log_level="info",
        # Live SSE streams never close on their own; without this, shutdown waits for them
        # until launchd force-kills us and agent runs are left orphaned.
        timeout_graceful_shutdown=5,
    )
    server = SwarmServer(config)
    for listener in sockets:
        host, port = listener.getsockname()
        print(f"Swarm listening on http://{host}:{port}", flush=True)  # noqa: T201
    await server.serve(sockets=sockets)


if __name__ == "__main__":
    asyncio.run(main())

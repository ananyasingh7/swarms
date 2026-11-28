# ABOUTME: Dashboard access control (adapted from an earlier project). Loopback callers are trusted;
# ABOUTME: tailnet callers must resolve via `tailscale whois` to an allowed login.
import ipaddress
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from swarm.gitops import run as _run

CommandRunner = Callable[[list[str]], Awaitable[tuple[int, str]]]


async def run_command(argv: list[str]) -> tuple[int, str]:
    from pathlib import Path

    return await _run(argv, Path.home(), 10.0)


logger = logging.getLogger(__name__)

TAILSCALE_LOGIN_HEADER = "tailscale-user-login"
_PUBLIC_PATHS = frozenset({"/health"})
# Agent endpoints authenticate with per-run bearer tokens instead (see api.py).
_AGENT_API_PREFIX = "/api/agent/"
_WHOIS_TTL_SECONDS = 300.0


class IdentityResolver(ABC):
    @abstractmethod
    async def login_for(self, client_ip: str) -> str | None:
        """Return the tailnet login that owns this address, or None if unknown."""


class TailscaleWhois(IdentityResolver):
    def __init__(
        self,
        tailscale_bin: str = "tailscale",
        runner: CommandRunner = run_command,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._tailscale_bin = tailscale_bin
        self._runner = runner
        self._clock = clock
        self._cache: dict[str, tuple[float, str | None]] = {}

    async def login_for(self, client_ip: str) -> str | None:
        cached = self._cache.get(client_ip)
        if cached and cached[0] > self._clock():
            return cached[1]
        return_code, output = await self._runner(
            [self._tailscale_bin, "whois", "--json", client_ip]
        )
        login: str | None = None
        if return_code == 0:
            try:
                login = json.loads(output)["UserProfile"]["LoginName"]
            except (json.JSONDecodeError, KeyError, TypeError):
                logger.error("Unreadable tailscale whois output for %s", client_ip)
        self._cache[client_ip] = (self._clock() + _WHOIS_TTL_SECONDS, login)
        return login


def is_loopback(client_ip: str | None) -> bool:
    if not client_ip:
        return False
    try:
        return ipaddress.ip_address(client_ip).is_loopback
    except ValueError:
        # In-process test transports report a placeholder host name.
        return client_ip == "testclient"


def is_origin_allowed(
    origin: str | None, host: str | None, allowed_origins: frozenset[str]
) -> bool:
    """Block cross-site browser requests (a web page poking at 127.0.0.1). Requests with no
    Origin (curl, native clients) and same-origin requests from the served UI are fine."""
    if origin is None:
        return True
    if origin in allowed_origins:
        return True
    return bool(host) and urlsplit(origin).netloc == host


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def host_name(host: str | None) -> str:
    """The name part of a Host header: "127.0.0.1:8710" -> "127.0.0.1", "[::1]:8710" -> "::1"."""
    value = (host or "").strip().lower()
    if value.startswith("["):
        return value[1 : value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def is_host_allowed(host: str | None, allowed_hosts: frozenset[str]) -> bool:
    """Defeats DNS rebinding: a hostile site that points its own domain at 127.0.0.1 still sends
    its own domain as Host, so only this Mac's names are served."""
    return host_name(host) in allowed_hosts


class AccessPolicy:
    """The one rule for who may use the control plane. HTTP requests go through it in the
    middleware below; WebSocket routes must ask it themselves, because HTTP middleware
    does not run for them."""

    def __init__(
        self,
        allowed_logins: frozenset[str],
        allowed_origins: frozenset[str],
        identity: IdentityResolver,
        allowed_hosts: frozenset[str] = LOOPBACK_HOSTS,
    ) -> None:
        self._allowed_logins = frozenset(login.strip().lower() for login in allowed_logins)
        self._allowed_origins = allowed_origins
        self._identity = identity
        self._allowed_hosts = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts)

    def _login_allowed(self, login: str | None) -> bool:
        return login is not None and login.strip().lower() in self._allowed_logins

    def origin_refusal(self, origin: str | None, host: str | None) -> str | None:
        if not is_host_allowed(host, self._allowed_hosts):
            logger.warning("Rejected request for host %s", host)
            return "Unknown host"
        if is_origin_allowed(origin, host, self._allowed_origins):
            return None
        logger.warning("Rejected cross-site request origin=%s", origin)
        return "Origin not allowed"

    async def who(self, proxied_login: str | None, client_ip: str | None) -> str:
        """The person behind an allowed request, for the audit trail."""
        if is_loopback(client_ip):
            return proxied_login or "local"
        return await self._identity.login_for(client_ip or "") or client_ip or "unknown"

    async def refusal(
        self,
        origin: str | None,
        host: str | None,
        proxied_login: str | None,
        client_ip: str | None,
    ) -> str | None:
        """Why this caller may not connect, or None if they may."""
        origin_refusal = self.origin_refusal(origin, host)
        if origin_refusal:
            return origin_refusal
        if is_loopback(client_ip):
            # `tailscale serve` proxies from loopback and stamps the caller's login; plain
            # loopback requests (this Mac) carry no such header and are trusted.
            if proxied_login is not None and not self._login_allowed(proxied_login):
                logger.warning("Rejected proxied login=%s", proxied_login)
                return "This tailnet user may not use Swarm"
            return None
        # A direct remote connection: never trust headers, ask Tailscale who owns the address.
        login = await self._identity.login_for(client_ip or "")
        if not self._login_allowed(login):
            logger.warning("Rejected remote client ip=%s login=%s", client_ip, login)
            return "This device may not use Swarm"
        return None


def make_auth_middleware(
    policy: AccessPolicy,
) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    async def auth_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith(_AGENT_API_PREFIX):
            return await call_next(request)
        origin, host = request.headers.get("origin"), request.headers.get("host")
        if request.method == "OPTIONS":
            # A preflight carries nothing that identifies the caller; only the origin rule applies.
            refusal = policy.origin_refusal(origin, host)
        else:
            refusal = await policy.refusal(
                origin,
                host,
                request.headers.get(TAILSCALE_LOGIN_HEADER),
                request.client.host if request.client else None,
            )
        if refusal:
            logger.warning("Refused %s %s: %s", request.method, path, refusal)
            return JSONResponse({"detail": refusal}, 403)
        request.state.actor = await policy.who(
            request.headers.get(TAILSCALE_LOGIN_HEADER),
            request.client.host if request.client else None,
        )
        return await call_next(request)

    return auth_middleware

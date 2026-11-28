# ABOUTME: Tests for the supporting pieces: quota polling (mocked HTTP), access policy,
# ABOUTME: alerts dedupe, settings key resolution, and the swarmctl argument parser.
import json

import httpx
import pytest

from swarm.alerts import Alerts
from swarm.auth import AccessPolicy, IdentityResolver, TailscaleWhois, is_loopback
from swarm.config import Settings
from swarm.ctl import parser
from swarm.quota import QuotaMonitor

pytestmark = pytest.mark.postgres


def openrouter_transport(key_data, credit_data):
    def handler(request: httpx.Request):
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": key_data})
        return httpx.Response(200, json={"data": credit_data})

    return httpx.MockTransport(handler)


async def test_openrouter_and_codex_polling(store, tmp_path):
    sessions = tmp_path / "codex" / "2026"
    sessions.mkdir(parents=True)
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / "codex_rollout_tail.jsonl"
    (sessions / "rollout-a-b.jsonl").write_text(fixture.read_text())
    http = httpx.AsyncClient(
        transport=openrouter_transport(
            {"limit": 10, "limit_remaining": 1}, {"total_credits": 20, "total_usage": 5}
        )
    )
    monitor = QuotaMonitor(store, tmp_path / "codex", "sk-test", http)
    samples = await monitor.poll_once()
    by_window = {(s.account, s.window): s.used_pct for s in samples}
    assert by_window[("openai", "five_hour")] == 78.0
    assert by_window[("openrouter", "key_limit")] == 90.0
    assert by_window[("openrouter", "credits")] is None  # balance is informational
    credit = next(s for s in samples if s.window == "credits")
    assert credit.status == "allowed" and "$15.00 left" in credit.source
    health = await monitor.health("openrouter", 85)
    assert health.status == "throttled"  # from the per-key limit at 90%
    await http.aclose()


@pytest.mark.parametrize(
    ("usage", "status"), [(9.9, "healthy"), (10.0, "exhausted"), (10.1, "exhausted")]
)
async def test_openrouter_blocks_at_zero_balance(store, tmp_path, usage, status):
    http = httpx.AsyncClient(
        transport=openrouter_transport({"limit": None}, {"total_credits": 10, "total_usage": usage})
    )
    monitor = QuotaMonitor(store, tmp_path / "none", "sk-test", http)
    await monitor.poll_once()
    assert (await monitor.health("openrouter", 90)).status == status
    await http.aclose()


async def test_openrouter_poll_failure_is_quiet(store, tmp_path):
    def boom(request):
        raise httpx.ConnectError("down")

    http = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    monitor = QuotaMonitor(store, tmp_path / "none", "sk-test", http)
    assert await monitor.poll_once() == []
    no_key = QuotaMonitor(store, tmp_path / "none", None, http)
    assert await no_key.poll_once() == []
    await http.aclose()


class FakeIdentity(IdentityResolver):
    def __init__(self, login):
        self.login = login

    async def login_for(self, client_ip):
        return self.login


async def test_access_policy():
    allowed = AccessPolicy(
        frozenset({"Me@x.com"}), frozenset(), FakeIdentity("me@x.com"), frozenset({"h"})
    )
    assert await allowed.refusal(None, "h", None, "127.0.0.1") is None
    assert await allowed.refusal(None, "h", None, "100.1.2.3") is None
    assert await allowed.refusal(None, "h", "bad@x.com", "127.0.0.1")
    denied = AccessPolicy(frozenset(), frozenset(), FakeIdentity("other@x.com"), frozenset({"h"}))
    assert await denied.refusal(None, "h", None, "100.1.2.3")
    assert await denied.refusal("http://evil.com", "h", None, "127.0.0.1")
    assert is_loopback("::1") and not is_loopback(None) and not is_loopback("garbage")


async def test_tailscale_whois_parses_and_caches():
    calls = []

    async def runner(argv):
        calls.append(argv)
        return 0, json.dumps({"UserProfile": {"LoginName": "me@x.com"}})

    whois = TailscaleWhois(runner=runner)
    assert await whois.login_for("100.1.1.1") == "me@x.com"
    assert await whois.login_for("100.1.1.1") == "me@x.com"
    assert len(calls) == 1


async def test_alerts_dedupe_without_target():
    alerts = Alerts("")
    assert await alerts.send("k", "one") is False
    assert await alerts.send("k", "two") is False
    assert alerts.history == ["one"]


async def test_alerts_send_through_hermes(tmp_path):
    fake = tmp_path / "hermes"
    log = tmp_path / "sent"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    alerts = Alerts("discord:#swarm", hermes_bin=str(fake))
    assert await alerts.send("k", "hello")
    assert "discord:#swarm" in log.read_text() and "hello" in log.read_text()


def test_settings_reads_only_openrouter_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text('OTHER_SECRET=x\nOPENROUTER_API_KEY="sk-or-1"\n')
    settings = Settings(hermes_env_file=env, openrouter_api_key=None)
    assert settings.resolved_openrouter_key() == "sk-or-1"
    assert Settings(openrouter_api_key="own").resolved_openrouter_key() == "own"
    assert (
        Settings(
            hermes_env_file=tmp_path / "missing", openrouter_api_key=None
        ).resolved_openrouter_key()
        is None
    )
    assert settings.worktrees_dir.name == "worktrees"


def test_ctl_parser():
    args = parser().parse_args(
        ["task", "create", "--title", "t", "--role", "r", "--depends", "a,b"]
    )
    assert args.depends == "a,b"
    args = parser().parse_args(["verdict", "reject", "--notes", "n"])
    assert args.decision == "reject"


def test_host_names_parse_and_dns_rebinding_is_refused():
    from swarm.auth import LOOPBACK_HOSTS, host_name, is_host_allowed

    assert host_name("127.0.0.1:8710") == "127.0.0.1"
    assert host_name("[::1]:8710") == "::1"
    assert host_name("Mac.Tail1.ts.net:8710") == "mac.tail1.ts.net"
    assert is_host_allowed("localhost:8710", LOOPBACK_HOSTS)
    assert not is_host_allowed("evil.example:8710", LOOPBACK_HOSTS)
    assert not is_host_allowed(None, LOOPBACK_HOSTS)


async def test_rebound_hostile_page_is_refused_even_from_loopback():
    policy = AccessPolicy(frozenset(), frozenset(), FakeIdentity(None))
    same_origin_rebind = await policy.refusal(
        "http://evil.example:8710", "evil.example:8710", None, "127.0.0.1"
    )
    assert same_origin_rebind == "Unknown host"
    assert (
        await policy.refusal("http://127.0.0.1:8710", "127.0.0.1:8710", None, "127.0.0.1") is None
    )

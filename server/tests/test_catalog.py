# ABOUTME: Unit tests for model tiers (catalog), the remaining-quota view, and chief session
# ABOUTME: rotation limits: pure functions, no database.
from datetime import UTC, datetime, timedelta

from swarm import catalog
from swarm.api import remaining_view
from swarm.spec import Target


def test_codex_tiers_follow_line_and_generation():
    newest = (6, 2)
    assert catalog.codex_tier("gpt-6.2-astra", newest) == "frontier"
    assert catalog.codex_tier("gpt-6-astra", newest) == "strong"
    assert catalog.codex_tier("gpt-6.2-sol", newest) == "frontier"  # ranked with Opus 5.5
    assert catalog.codex_tier("gpt-6.1-sol", newest) == "strong"
    assert catalog.codex_tier("gpt-6-sol", newest) == "standard"
    assert catalog.codex_tier("gpt-6-luna", newest) == "cheap"
    assert catalog.codex_tier("gpt-6.1-terra", newest) == "standard"


def test_grok_tiers():
    newest = (4, 7)
    assert catalog.grok_tier("grok-4.7", newest) == "frontier"
    assert catalog.grok_tier("grok-4.7-build-fast", newest) == "standard"
    assert catalog.grok_tier("grok-4.6", newest) == "strong"
    assert catalog.grok_tier("grok-4.5", newest) == "standard"


def test_claude_and_alias_tiers():
    assert catalog.default_tier(Target(harness="claude", model="claude-opus-5-5")) == "frontier"
    assert catalog.default_tier(Target(harness="claude", model="sonnet")) == "strong"
    assert catalog.default_tier(Target(harness="opencode", model="x/some-flash")) == "cheap"


def test_codex_models_come_from_its_cache(tmp_path, monkeypatch):
    cache = tmp_path / "models_cache.json"
    cache.write_text(
        '{"models": [{"slug": "gpt-9-astra", "display_name": "GPT-9-Astra", "visibility": "list"},'
        ' {"slug": "hidden", "visibility": "hide"}]}'
    )
    monkeypatch.setattr(catalog, "CODEX_MODELS_CACHE", cache)
    monkeypatch.setitem(catalog._state, "codex_mtime", None)
    codex = [e for e in catalog.catalog() if e.family == "Codex" and e.listed]
    assert [(e.target.model, e.tier, e.note) for e in codex] == [
        ("gpt-9-astra", "frontier", "GPT-9-Astra")
    ]


def test_remaining_view_shows_left_and_resets_expired_windows():
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    row = {"status": "allowed", "source": "x", "updated_at": now}
    windows = [
        {
            **row,
            "account": "anthropic",
            "window_name": "seven_day",
            "used_pct": 17.0,
            "resets_at": now + timedelta(days=2),
        },
        {
            **row,
            "account": "anthropic",
            "window_name": "five_hour",
            "used_pct": 15.0,
            "resets_at": now + timedelta(hours=1),
        },
        {
            **row,
            "account": "openai",
            "window_name": "five_hour",
            "used_pct": 96.0,
            "resets_at": now - timedelta(hours=3),
        },
        {
            **row,
            "account": "openrouter",
            "window_name": "credits",
            "used_pct": None,
            "resets_at": None,
            "source": "openrouter $4.48 left",
        },
    ]
    view = remaining_view(windows, ["anthropic", "openai", "openrouter", "xai"], now)
    assert [(w["label"], w["left_pct"]) for w in view["anthropic"]["windows"]] == [
        ("5h", 85.0),
        ("weekly", 83.0),
    ]
    assert view["openai"]["windows"][0]["left_pct"] == 100.0
    assert view["openai"]["windows"][0]["reset"] is True
    assert view["openrouter"]["balance_usd"] == 4.48
    assert view["xai"] == {"windows": [], "balance_usd": None}

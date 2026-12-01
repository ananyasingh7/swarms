# ABOUTME: The model catalog: every harness:model the swarm can run, ranked frontier → cheap, so
# ABOUTME: the setup form, the chief, and failover agree. Codex and Grok lists come from their CLIs.
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from swarm.spec import Target

logger = logging.getLogger(__name__)

# Weakest first. A tier's index is its rank.
TIERS: tuple[str, ...] = ("cheap", "standard", "strong", "frontier")
TIER_GUIDE = {
    "frontier": "hard design decisions, tricky bugs, risky or cross-cutting changes",
    "strong": "normal features, refactors, reviews of non-trivial work",
    "standard": "small well-specified features, tests, routine reviews",
    "cheap": "boilerplate, docs, config, renames, simple edits, quick research",
}
COST = {"frontier": "$$$$", "strong": "$$$", "standard": "$$", "cheap": "$"}


@dataclass(frozen=True)
class CatalogEntry:
    target: Target
    tier: str
    cost: str  # relative: $ … $$$$
    note: str  # display name
    family: str  # Claude | Codex | Grok | OpenRouter | Hermes
    listed: bool = True  # aliases kept for lookups only are not offered in the form

    def view(self, installed: set[str]) -> dict:
        return {
            "label": self.target.label(),
            "harness": self.target.harness,
            "model": self.target.model,
            "provider": self.target.provider,
            "tier": self.tier,
            "cost": self.cost,
            "note": self.note,
            "family": self.family,
            "installed": self.target.harness in installed,
        }


def _entry(harness, model, tier, note, family, provider=None, listed=True) -> CatalogEntry:
    target = Target(harness=harness, model=model, provider=provider)
    return CatalogEntry(target, tier, COST[tier], note, family, listed)


_CLAUDE = (
    _entry("claude", "claude-opus-5-5", "frontier", "Claude Opus 5.5", "Claude"),
    _entry("claude", "claude-sonnet-5-5", "strong", "Claude Sonnet 5.5", "Claude"),
    _entry("claude", "claude-haiku-5-5", "standard", "Claude Haiku 5.5", "Claude"),
    # Aliases older specs use; Claude Code resolves them to the latest model.
    _entry("claude", "opus", "frontier", "Claude Opus (latest)", "Claude", listed=False),
    _entry("claude", "sonnet", "strong", "Claude Sonnet (latest)", "Claude", listed=False),
    _entry("claude", "haiku", "standard", "Claude Haiku (latest)", "Claude", listed=False),
)
_OTHERS = (
    _entry("hermes", None, "strong", "Hermes (its configured Grok model)", "Hermes"),
    _entry(
        "opencode",
        "openrouter/z-ai/glm-5.3-flash",
        "cheap",
        "GLM 5.3 Flash (opencode)",
        "OpenRouter",
    ),
    _entry(
        "pi",
        "~z-ai/glm-flash-latest",
        "cheap",
        "GLM Flash (pi)",
        "OpenRouter",
        provider="openrouter",
    ),
    _entry("codex", None, "strong", "Codex (its configured model)", "Codex", listed=False),
)
# Used until `grok models` has answered (or when it cannot).
_GROK_FALLBACK = ("grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5")

CODEX_MODELS_CACHE = Path.home() / ".codex" / "models_cache.json"
# Used until `agy models` has answered: (model id, display name).
_AGY_FALLBACK = (
    ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
)
_state: dict = {
    "grok": list(_GROK_FALLBACK),
    "agy": list(_AGY_FALLBACK),
    "codex_mtime": None,
    "codex": [],
}
# One effort level per Antigravity model is offered in the form; the rest stay usable in YAML.
_AGY_LISTED = {
    "gemini-4-neon-high",
    "gemini-4-hydrogen-high",
    "gemini-4-carbon-high",
    "gemini-4-argon-high",
    "gemini-3.8-flash-medium",
    "claude-opus-5-5-high",
    "claude-sonnet-5-5-medium",
    "gpt-oss-120b-medium",
}


def _version(slug: str) -> tuple[int, ...]:
    match = re.search(r"(\d+(?:\.\d+)*)", slug)
    return tuple(int(part) for part in match.group(1).split(".")) if match else (0,)


def _recent(version: tuple[int, ...], newest: tuple[int, ...]) -> bool:
    """This generation or the one just before it (6.2 and 6.1 when 6.2 is newest)."""
    padded = (*version, 0)[:2]
    top = (*newest, 0)[:2]
    return padded >= (top[0], top[1] - 1)


def codex_tier(slug: str, newest: tuple[int, ...]) -> str:
    """Astra is OpenAI's most capable line, Sol the go-to, Terra balanced, Luna the cheap one;
    older generations step down a tier."""
    name = slug.lower()
    version = _version(slug)
    if any(hint in name for hint in ("luna", "mini", "nano")):
        return "cheap"
    if "astra" in name:
        return "frontier" if version >= newest else "strong"
    if "sol" in name:
        # The newest Sol is ranked with Opus: same-tier peers (order is in FAILOVER_PAIRS).
        if version >= newest:
            return "frontier"
        return "strong" if _recent(version, newest) else "standard"
    return "standard"


def grok_tier(model: str, newest: tuple[int, ...]) -> str:
    if "fast" in model or "mini" in model:
        return "standard"
    version = _version(model)
    if version >= newest:
        return "frontier"
    return "strong" if _recent(version, newest) else "standard"


def _codex_entries() -> list[CatalogEntry]:
    try:
        mtime = CODEX_MODELS_CACHE.stat().st_mtime
    except OSError:
        return []
    if _state["codex_mtime"] != mtime:
        try:
            models = json.loads(CODEX_MODELS_CACHE.read_text()).get("models", [])
        except (OSError, ValueError):
            models = []
        listed = [
            model
            for model in models
            if isinstance(model, dict) and model.get("visibility") == "list" and model.get("slug")
        ]
        newest = max((_version(m["slug"]) for m in listed), default=(0,))
        _state["codex"] = [
            _entry(
                "codex",
                model["slug"],
                codex_tier(model["slug"], newest),
                model.get("display_name") or model["slug"],
                "Codex",
            )
            for model in listed
        ]
        _state["codex_mtime"] = mtime
    return _state["codex"]


def _grok_entries() -> list[CatalogEntry]:
    models = _state["grok"]
    newest = max((_version(m) for m in models if "fast" not in m), default=(0,))
    return [
        _entry("grok", model, grok_tier(model, newest), _grok_name(model), "Grok")
        for model in models
    ]


def agy_tier(model: str) -> str:
    """Neon and Hydrogen offer the deepest (xhigh) reasoning, so they rank highest; Flash is
    the cheap line. These are estimates: override a tier in the form or swarm.yaml."""
    name = model.lower()
    if "flash" in name:
        return "cheap"
    if "neon" in name or "hydrogen" in name or "opus" in name:
        return "frontier"
    if "carbon" in name or "argon" in name or "sonnet" in name or "orchestrator" in name:
        return "strong"
    return "standard"


def _agy_entries() -> list[CatalogEntry]:
    return [
        _entry(
            "agy",
            model,
            agy_tier(model),
            f"{name} (Antigravity)",
            "Antigravity",
            listed=model in _AGY_LISTED,
        )
        for model, name in _state["agy"]
    ]


async def refresh_agy_models(timeout: float = 45.0) -> list[tuple[str, str]]:
    """Ask the Antigravity CLI which models this account can use (run once at startup)."""
    try:
        process = await asyncio.create_subprocess_exec(
            "agy",
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (OSError, TimeoutError):
        return _state["agy"]
    found = re.findall(r"^([a-z0-9][\w.-]*)\t(.+)$", out.decode(errors="replace"), re.M)
    if found:
        _state["agy"] = [(model, name.strip()) for model, name in found]
    return _state["agy"]


def _grok_name(model: str) -> str:
    return " ".join(part.capitalize() if part.isalpha() else part for part in model.split("-"))


async def refresh_grok_models(timeout: float = 30.0) -> list[str]:
    """Ask the grok CLI which models this account can use (run once at startup)."""
    try:
        process = await asyncio.create_subprocess_exec(
            "grok",
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (OSError, TimeoutError):
        return _state["grok"]
    found = re.findall(r"^\s*[*-]\s+([a-z0-9][\w.-]*)", out.decode(errors="replace"), re.M)
    if found:
        _state["grok"] = found
    return _state["grok"]


def catalog() -> list[CatalogEntry]:
    return [*_CLAUDE, *_codex_entries(), *_grok_entries(), *_agy_entries(), *_OTHERS]


# Who takes over first when an agent of this tier runs out of quota: the first of these on a
# provider that still has capacity. A frontier agent steps down to the mid tier first (Sonnet 5.5),
# so a throttled chief never lands on Opus 5.5 again; GPT-6.2-Sol is the same-tier stand-in next.
FAILOVER_PAIRS: dict[str, tuple[Target, ...]] = {
    "frontier": (
        Target(harness="claude", model="claude-sonnet-5-5"),
        Target(harness="codex", model="gpt-6.2-sol"),
    ),
    "strong": (Target(harness="claude", model="claude-sonnet-5-5"),),
}


def tier_rank(tier: str | None) -> int:
    return TIERS.index(tier) if tier in TIERS else TIERS.index("standard")


def _same(a: Target, b: Target) -> bool:
    return a.harness == b.harness and (a.model or None) == (b.model or None)


def lookup(target: Target) -> CatalogEntry | None:
    return next((entry for entry in catalog() if _same(entry.target, target)), None)


_CHEAP_HINTS = ("flash", "mini", "nano", "lite", "haiku", "small", "free", "luna")
_FRONTIER_HINTS = ("opus", "astra", "max")


def default_tier(target: Target) -> str:
    """The catalog's tier for a target, else a guess from the model's name."""
    entry = lookup(target)
    if entry:
        return entry.tier
    name = (target.model or "").lower()
    if any(hint in name for hint in _CHEAP_HINTS):
        return "cheap"
    if any(hint in name for hint in _FRONTIER_HINTS):
        return "frontier"
    return "standard"

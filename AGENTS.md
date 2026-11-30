<!-- ABOUTME: Developer guide for agents and humans working on the Swarm codebase itself. -->

# Swarm (developer notes)

## Layout

| Path | What |
|---|---|
| `server/swarm/adapters/` | One adapter per harness: headless full-permission argv + stdout → `AgentEvent`s |
| `server/swarm/dispatcher.py` | The deterministic supervisor (ticks, failover, handoff, merges) |
| `server/swarm/runner.py` | Spawns runs (own process group, scrubbed env, stdin closed) |
| `server/swarm/quota.py`, `policy.py` | Account health and failover choice (pure, unit-tested) |
| `server/swarm/catalog.py` | Known models and their tiers (cheap → frontier) used by the form, chief, and failover |
| `server/swarm/prompts.py` | Role instructions, task/handoff/chief prompts |
| `server/swarm/api.py`, `ctl.py` | HTTP API and the `swarmctl` client agents use |
| `server/swarm/store/` | asyncpg store + SQL migrations (db `swarm`, tests `swarm_test`) |
| `server/tests/fixtures/` | stdout recorded from real runs of each harness |
| `web/` | Next.js static dashboard styled after Herdr (graphite theme, Geist + JetBrains Mono); `src/app/herdr.css` |

## Hard rules

1. Every harness command must run with full permissions (tested in `test_adapters.py`).
2. Subprocesses get `stdin=/dev/null`. opencode and pi hang forever otherwise.
3. Agents only get their own provider's credentials. `runner.scrubbed_environ` drops
   `*API_KEY*/*TOKEN*/*SECRET*` and Claude Code's nesting markers.
4. Never touch `~/.hermes` state, Hermes gateways you already run, other local projects, or other Postgres
   databases. Only `OPENROUTER_API_KEY` is read from `~/.hermes/.env`.
5. No silent failures: every run exit, handoff, hold, and merge is an event.
6. Merge guardrails live in code (`Dispatcher.verdict`), never in prompts.

## Harness facts (verified against installed versions, 2026-11)

- claude 2.1.332: `rate_limit_event.rate_limit_info.unifiedWindows.{five_hour,seven_day}.utilization`
  is a 0–1 fraction; `resetsAt` is Unix seconds.
- codex 0.172.0: `exec --json` has no rate limits. Read them from
  `~/.codex/sessions/**/rollout-*<thread_id>.jsonl` (`payload.rate_limits.primary/secondary`).
  `exec resume` has no `-C`, so set the process cwd instead.
- pi 1.6.0: default provider is a local MLX server (`omlx` on :8000). Always pass
  `--provider/--model`. A failed run ends with `auto_retry_end` *after* `agent_end`.
- hermes 0.23.3: plain-text stdout. `--usage-file` gives session id, cost, and failure.
- OpenRouter: `/credits` is lifetime purchased vs used, a balance, not a window.

## Commands

```bash
cd server && source .venv/bin/activate
pytest                      # unit + Postgres + live-API flows with scripted fake agents
ruff check . && ruff format --check .
cd ../web && npm test && npm run lint && npm run build
./scripts/install-service.sh   # restart the service after server or UI changes
./scripts/staging.sh up; ./scripts/staging.sh seed; ./scripts/staging.sh down  # smoke test on :8799 (docs/staging.md)
```

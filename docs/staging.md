<!-- ABOUTME: How to run a throwaway Swarm control plane from a worktree to smoke-test it. -->
# Staging: smoke-test a worktree without touching prod

`scripts/staging.sh` runs a throwaway control plane from any checkout, so a change can be
smoke-tested end to end before it reaches the launchd service on port 8710.

```bash
scripts/staging.sh up [--live] [checkout]   # default checkout: the worktree this script is in
scripts/staging.sh seed [--live]            # create the smoke projects and wait for them
scripts/staging.sh down                     # stop it, drop its database, delete its data
```

## What is isolated

| Thing | Prod | Staging |
|---|---|---|
| Port | 8710 | 8799 (`SWARM_STAGING_PORT` to change) |
| Database | `swarm` | `swarm_staging_<timestamp>`, created by `up`, dropped by `down` |
| Data folder | `~/swarm-data` | `$TMPDIR/swarm-staging/<timestamp>/data` (worktrees, runs, bin) |
| Smoke repos | — | `$TMPDIR/swarm-staging/<timestamp>/repos/<project>` |
| `.env` | `~/swarm-data/.env` | none (`SWARM_ENV_FILE` points at a file that does not exist) |
| Environment | launchd's `SWARM_*` | `env -i` with only the variables `up` sets |
| Tailnet | listens if Tailscale is up | off (`SWARM_LISTEN_ON_TAILNET=false`) |
| Alerts | `hermes send` | off (`SWARM_ALERT_TARGET` empty) |
| Codex sessions | `~/.codex/sessions` | empty folder under the staging data dir |
| Hermes key | `~/.hermes/.env` | not read (fake runs); read for the OpenRouter key only with `--live` |

`up` copies prod's PATH and HOME from `scripts/install-service.sh`, so the same CLIs are
found. The staging process gets `PYTHONPATH=<checkout>/server` so `python -m swarm.ctl`
resolves from agents' task worktrees.

Agents never see `SWARM_*` variables (the runner strips them), so a staging agent cannot reach
prod's API. The process reaper only stops processes under the folders the staging server owns.

`up` refuses to run while another staging run is recorded, and `down` refuses to drop anything
that is not named `swarm_staging_<14 digits>` or to delete a folder outside `$TMPDIR/swarm-staging`.

## Requirements

- Postgres running locally (`psql` and `createdb` on PATH), as for prod.
- The checkout has a venv: `cd server && uv venv --python 3.13 .venv && uv pip install --python .venv/bin/python -r requirements.txt`.
  `up` says this if it is missing.
- For `--live`: the `pi` harness on PATH and an OpenRouter key (`OPENROUTER_API_KEY` in
  `~/.hermes/.env`, as prod reads it).

## Seed

`seed` creates four small projects (`wc-lite`, `wisp-maze`, `sleigh-watch`, `unit-swap`), each
with a git repo, one builder, one verifier, and one or two tasks, then starts them and waits for
every task (including the verifier's reviews) to settle. Timeout: `SWARM_STAGING_TIMEOUT`
seconds (default 600; 900 with `--live`).

Default (fake): the fake harness runs scripted agents. It makes no provider calls and reports
$0.01 per run. Fake agents can only fail over to other fake targets; a fake failure never
moves to a paid harness.

`--live` (opt-in, needs `up --live`): every agent is pi on `~z-ai/glm-flash-latest` via
OpenRouter, the cheap tier only, and each project has
- `max_turns_per_task: 2`, `max_attempts_per_task: 1`, `max_review_turns: 1`
- `run_timeout_minutes: 10`, `max_concurrent: 2`
- `daily_budget_usd: {openrouter: 0.5}`, enforced by the dispatcher

Re-running `seed` on the same server fails: project names are taken. Run `down` then `up` first.

## Report

After the tasks settle, `seed` prints one row per project:

```
PROJECT        DONE  FAILED  RUNS    TOKENS     COST     WALL
wc-lite           2       0     6       n/a  $0.0200       2s
```

- **DONE**: seeded tasks that finished. Verifier reviews are not counted here.
- **FAILED**: every failed task, reviews included. Any failure or unsettled task makes `seed` exit 1.
- **RUNS**, **COST**: from the `runs` table.
- **TOKENS**: uncached input plus output, excluding cache reads (they repeat context every turn).
  Read from `run_usage` when the build has that table; otherwise summed from the usage/result
  event payloads. `n/a` means nothing reported tokens: the fake agent does not, and Claude's
  result events carry only cost.
- **WALL**: project creation to the last task finishing; `open` if anything is unsettled.

## Known limits

- Staging serves the API, not the dashboard, unless `web/out` exists in the checkout.
- Startup still reads `~/.codex/models_cache.json` and runs the `grok` and `agy` CLIs (if
  installed) to refresh model lists. Those are outside `$TMPDIR` and are not swarm data; the
  staging run itself never writes to them.
- Tokens: `run_usage` lands with the metrics work; until it is on your branch the report falls
  back to event payloads, which only some harnesses fill.
- `scripts/staging.sh` expects the Postgres server at `localhost` as your OS user, as prod does.

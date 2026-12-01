# Metrics baseline: what the swarm measures today

Scope: tokens, cost, latency, and bytes, as recorded by the server at commit `59aaaa6` (main).
Goal: a baseline for token use per task and per chief tick, plus API latency and bytes per
dashboard load and poll. Read-only research; no code changed.

## TL;DR

- **Tokens are not stored.** The only per-run spend number is `runs.cost_usd`. Token counts
  arrive from four of the seven harnesses (Claude, Codex, OpenCode, Hermes). Claude, the primary harness, drops its counts; the other three keep them only as raw data, or
  kept only as raw JSON inside `events.payload` (Codex, OpenCode, Hermes).
- **Latency is measured for agent and mutating API calls only** (`audit_log.duration_ms`).
  GET requests, which is all dashboard polling, are not timed. No p50/p95 is computed anywhere.
- **Bytes are not measured.** Responses are not gzip-compressed, and nothing counts bytes
  sent to the dashboard or over SSE/WebSocket.
- **Dispatch-to-start latency is not recorded.** `runs.started_at` is written at spawn, and
  no timestamp is kept for when a task became ready or was picked.

## 1. What is recorded today

### 1.1 Schema (`server/swarm/store/migrations/`)

| Table | Token / cost / time fields | Notes |
|---|---|---|
| `runs` (001) | `cost_usd`, `started_at`, `last_event_at`, `ended_at`, `kind` (work/chief/verify), `harness`, `model`, `account`, `status`, `exit_reason` | No token columns. `started_at` defaults to `now()` at insert (`migrations/001_init.sql:78`; `store/db.py:313` `create_run` sets nothing), which is effectively spawn time. |
| `run_tokens` (001) | none | Per-run bearer tokens for agent auth. Not usage. |
| `events` (001) | `payload JSONB`, `ts` | Every adapter event is written here, including `usage` payloads with `tokens`, and codex `result.usage`. Token data exists only here, unaggregated. |
| `tasks` (001, 002) | `attempts`, `turns`, `updated_at` | `turns` is a counter, not tokens. `updated_at` is overwritten on every change, so transition times are lost. |
| `quota_samples` (001) | `used_pct`, `resets_at`, `ts` | Per-account window utilization. Good time series, but no token link. |
| `audit_log` (003) | `ts`, `duration_ms`, `status`, `action`, `target` | Only `/api/agent/*` calls and non-GET `/api/*` calls (`api.py:915-941`). Excludes every GET and `/api/audit/view`. |

### 1.2 Per-harness usage parsing

| Harness | Adapter | Cost | Input/output tokens | Cache tokens | Where it ends up |
|---|---|---|---|---|---|
| claude | `adapters/claude.py` `_result` | `total_cost_usd` → `runs.cost_usd` (set, not added) | **Dropped.** The stream-json `result` has `usage` (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`) and `duration_api_ms`, verified in `tests/fixtures/claude.jsonl`. `_result` only forwards `success`, `text`, `cost_usd`, `session_id`. | Dropped | Nowhere |
| codex | `adapters/codex.py` line ~105 | Always 0 (no cost field) | `turn.completed.usage`: `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens` | Yes (`cached_input_tokens`) | Only in `events.payload` of the `result` event. Not in `runs`. |
| grok | inherits claude | 0 (no cost field in stream) | Same stream-json as claude, so dropped | Dropped | Nowhere |
| opencode | `adapters/opencode.py` `step_finish` | `part.cost` → `usage` event → `runs.cost_usd` | `part.tokens` (raw, in event payload) | in payload | Event payload only |
| pi | `adapters/pi.py` ~106 | `usage.cost.total` → `usage` event | Dropped | Dropped | Cost only |
| hermes | `adapters/hermes.py` `after_run` | `estimated_cost_usd`, `cost_status` (often `unknown`, i.e. 0) | `--usage-file` JSON has `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, `total_tokens`, `api_calls` | Yes | Only `total_tokens` goes into the event payload. The rest is left on disk in the run's artifacts directory and is not parsed beyond `total_tokens`. |
| agy | `adapters/agy.py` | none | none | none | nothing |

Two consequences:

1. The primary harness (claude) has no token data at all in the database. Per-task token
   cost cannot be computed for it today.
2. `cost_usd` for codex, grok, and most hermes runs is 0 because the harness reports none.
   A zero is indistinguishable from "unknown", so cost totals undercount for those harnesses.

### 1.3 Timing

- `runs.started_at` / `ended_at`: spawn and exit. Average duration is in `store/db.py:performance()`.
- `runs.last_event_at`: updated on every event (`db.py:336`). Used for stall detection.
- `events.ts`: per-event server time, usable to reconstruct first-output latency, but no query does it.
- Dispatcher tick: `dispatch_interval_seconds` = 5 s (`config.py:33`). Each tick walks every
  project (`dispatcher.py:132`). No tick duration is recorded.
- Chief wake: `_maybe_wake_chief` (`dispatcher.py:807`) uses `heartbeat_minutes` (10) and
  `routine_wake_minutes` (5). Not recorded per tick. Whether a wake ran, and why, is inferred
  from `run_started` events.

### 1.4 Prompt sizes (the main token driver)

- The chief prompt is `chief_prompt()` (`prompts.py:269`): board digest + news since last tick
  + messages + goal. Its size is not recorded.
- Resumed chief sessions re-read their whole history on every tick. `max_session_turns` = 6
  (`spec.py:132`) caps this, and `dispatcher.py:851` states the cost growth in a comment. The
  rate of growth is not measured.
- Handoff briefings (`prompts.handoff_briefing`) embed up to 600 chars of each final message
  and the last checkpoint. Size not recorded.
- Work-run prompts are stored in full in `runs.prompt` and `runs.instructions`
  (`runner.py` `create_run`). These are the largest per-run text, but their size is not
  summed anywhere.

### 1.5 Bytes

- **Event payloads:** text, thinking, and tool output are clipped to 4000 chars (`base.py:clip`),
  and tool inputs to 2000. Every event is stored, so `events` is the largest table. Its size is
  not reported.
- **Stderr:** up to 200 events per run (`_MAX_STDERR_EVENTS`), 2000 chars each.
- **Raw lines:** up to 500 per run (`_MAX_RAW_EVENTS`).
- **HTTP responses:** no compression middleware (`grep` for GZip/brotli/compress: none in
  `server/swarm`). Project view includes `spec_yaml`, all `agents`, all `tasks`, 50
  `recent_runs`, 50 `messages`, and `quota`. Event seeds up to 2000 rows.
- **SSE / WebSocket:** `/api/stream` (SSE, `api.py:677`) and `/api/ws` (WebSocket,
  `api.py:712`). Each event is sent as JSON. Bytes per connection are not counted.

## 2. Dashboard polling (from `web/src`)

| Resource | Interval | Where |
|---|---|---|
| `/projects` | 10 s | `app/page.js:89` |
| `/quota` | 30 s (home), 15 s (Pages) | `app/page.js:90`, `components/Pages.js:41` |
| `/projects/{id}` (board) | 8 s | `app/page.js:115` (cached) |
| `/system/access` | 10 s | `components/System.js:13` |
| `/audit?…` | 10 s | `components/Performance.js:24` |
| `/performance` | 30 s | `components/Performance.js:61` |
| `/tasks/{id}` | 5 s | `components/Details.js:169` |
| `/events?…` seeds | once per view; `limit=300` (home), `600` (Pages, no `exclude`), `2000` (run detail) | `page.js:123`, `Pages.js:119`, `Details.js:117` |

Polls are skipped while `document.hidden` (`useSwarm.js:40`). The live stream is a
WebSocket (`lib/live.mjs`) with backoff up to 10 s. Tabs open at once: each one holds its own
socket and timers.

Estimated request rate for one visible home tab (ignoring SSE): board 7.5/min, projects 6/min,
quota 2/min, audit 6/min on the Performance tab. Bytes per request are unknown until measured.

## 3. Gap list against the goal metrics

| Goal metric | Today | Gap |
|---|---|---|
| Tokens per task, by run kind | Not stored. Claude dropped; others in raw events | Need per-run `input/output/cache_read/cache_write/reasoning` tokens from every adapter, rolled up to task and kind |
| Chief tokens per tick | Not computed. Chief runs exist (`runs.kind='chief'`) with cost only | Need token columns plus a `tick` record (trigger, news count, prompt bytes, digest bytes) |
| Cost per run | `cost_usd`, 0 when unknown | Need `cost_source` (reported / estimated / unknown) so zeros are not read as free |
| Context growth per resumed session | Not measured | Need `cache_read_tokens` per turn, and `session_turns` on the run |
| Dispatch → start latency | Not recorded | Need `dispatched_at` (when the dispatcher picked the task) and `spawned_at`; `started_at` is then the spawn time |
| Time to first output | Derivable from `events.ts` but not queried | Need `first_output_at` on runs |
| API p50 / p95 latency | Only mutating and agent calls, as a single `duration_ms` per row, no percentiles | Need timing for all routes, histogram per route (fixed buckets), not one row per request |
| Bytes per dashboard page load | Not measured | Need response bytes per route, and the static asset bytes of a page load |
| Bytes per poll | Not measured | Need response bytes for each polled route, per interval |
| Bytes per SSE / WS event | Not measured | Need bytes sent per event and per connection |
| Event storage growth | Not reported | Need bytes per run, per event kind (`pg_column_size(payload)` works today) |
| Compression | None | Gzip/brotli would cut poll and seed bytes; needs measuring before adopting |

## 4. Proposed minimal schema

Keep it to three additions. Everything else can be derived with queries.

```sql
-- 004_metrics.sql

-- 1. Per-run usage, written once per run (from the harness result, or the usage file).
CREATE TABLE run_usage (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    input_tokens BIGINT NOT NULL DEFAULT 0,      -- uncached input
    output_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    reasoning_tokens BIGINT NOT NULL DEFAULT 0,
    api_calls INT NOT NULL DEFAULT 0,
    api_ms INT,                                   -- harness-reported API time, when given
    cost_usd DOUBLE PRECISION,                    -- NULL = unknown, not 0
    cost_source TEXT NOT NULL DEFAULT 'unknown',  -- reported | estimated | unknown
    usage_source TEXT NOT NULL,                   -- claude.result | codex.turn | hermes.file | ...
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Run phase timestamps (added to runs; NULL for old rows).
ALTER TABLE runs ADD COLUMN dispatched_at TIMESTAMPTZ;   -- dispatcher chose this run
ALTER TABLE runs ADD COLUMN first_output_at TIMESTAMPTZ; -- first normalized event
ALTER TABLE runs ADD COLUMN session_turns INT;           -- chief/resume depth at spawn

-- 3. Chief ticks: one row per chief wake, whether or not a run was spawned.
CREATE TABLE chief_ticks (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    trigger TEXT NOT NULL,             -- news | heartbeat | batch | none
    news_count INT NOT NULL DEFAULT 0,
    prompt_bytes INT NOT NULL,
    digest_bytes INT NOT NULL,
    resumed BOOLEAN NOT NULL,
    ts TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX chief_ticks_project ON chief_ticks (project_id, ts DESC);
```

Route latency and bytes do not go in Postgres. Keep them in memory as fixed-bucket
histograms per route (`le` buckets in ms, plus request and response byte sums), flushed once
a minute into a `http_rollups(minute, route, status, count, sum_ms, bucket_counts, bytes_out)`
table, or exposed on a `/api/metrics` endpoint. Writing one audit row per GET would add more
write load than it removes.

Adapter change (smallest possible): have each adapter's result event carry a normalized
`usage` dict (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`,
`reasoning_tokens`, `api_calls`, `cost_usd`, `cost_source`). `runner.py` `handle()` already
sees every `result` and `usage` event (around `runner.py:264`), so it can write `run_usage`
there with no other plumbing. Claude's `_result` is the one change that matters most.

## 5. Script design: `scripts/metrics_report.py` (read-only)

Purpose: print baselines and re-run them after each change to compare.

Inputs: `SWARM_DATABASE_URL` (or the default DSN from config), optional `--project`, `--since`,
`--json` for machine output. Use a read-only transaction (`SET TRANSACTION READ ONLY`) and a
single connection. It must never write.

Sections (each a separate query, so a missing table reports as "not recorded yet" rather than
failing):

1. **Tokens per task, by run kind.** Join `runs` → `run_usage` → `tasks`. Group by `kind`
   (work/chief/verify), harness, and model. Report p50 / p95 / sum of each token column.
   Until `run_usage` exists, fall back to `cost_usd` and count runs with `cost_source` unknown.
2. **Chief tokens per tick.** From `chief_ticks` joined to `run_usage`: tokens per tick by
   `trigger` and `resumed`, plus the tick count per hour.
3. **Dispatch and start latency.** `started_at - dispatched_at` and `first_output_at -
   started_at`, with `percentile_cont(0.5/0.95)`. Shows "not recorded" until the columns are populated.
4. **Run duration.** `ended_at - started_at` by harness, from existing columns, so it works
   today.
5. **Event bytes.** `sum(pg_column_size(payload))` grouped by `kind`, and per run. Works today.
6. **Table sizes.** `pg_total_relation_size` for `events`, `runs`, `audit_log`, `quota_samples`.
7. **API latency (interim).** p50 / p95 of `audit_log.duration_ms` by `action`. Covers mutating
   and agent routes only; the output says so.
8. **Bytes per page load and per poll (live, optional `--probe URL`).** Using `curl`-equivalent
   requests (`httpx`), for each polled route: request N times, record body bytes, `Content-Encoding`
   and time-to-first-byte / total time, p50 / p95. Then sum the bytes of the static assets for
   the home page, from the Next build manifest. Probe only the local server, read-only GETs.

Output: a markdown table per section, plus `--json` with the same numbers. The script
prints `not recorded` for any section whose data does not exist yet; it never invents a zero.

Run: `cd server && source .venv/bin/activate && python ../scripts/metrics_report.py --since 7d`.

## 6. Recommendation

1. **Start with the adapters, not the schema.** Claude's `result.usage` is already in the
   stream and is dropped in one function. Capturing it alone gives per-task token data for the
   primary harness. Add the fixture assertion that `usage` reaches `run_usage`.
2. **Add `run_usage` and `cost_source`.** Then `cost_usd` stops hiding unknowns.
3. **Add `chief_ticks`.** This is the number the goal is about: chief tokens per tick, and
   how fast resumed sessions grow. `max_session_turns` should be tuned from that data.
4. **Run `scripts/metrics_report.py` once on current data** to record the baseline before any
   optimization. Today's answers are: run duration, event bytes, table sizes, and interim API
   latency. Everything token-related reads "not recorded" until step 1 lands.
5. **Measure bytes before adding gzip.** Run the probe mode on the current server to get the
   uncompressed baseline first.

## Sources

Code, read at commit `59aaaa6`:
- `server/swarm/store/migrations/001_init.sql`, `002_team.sql`, `003_audit.sql`
- `server/swarm/store/db.py` (`create_run` 313, `touch_run` 336, `performance` 559, `run_tokens` 721)
- `server/swarm/runner.py` (`handle` and cost logic ~260–270, `_supervise`, `_MAX_*` limits)
- `server/swarm/adapters/{base,claude,codex,grok,opencode,pi,hermes,agy}.py`
- `server/swarm/events.py`, `server/swarm/dispatcher.py` (tick 132, chief wake 807–870)
- `server/swarm/api.py` (project view, SSE `/stream` 677, WS 712, audit middleware 915–941)
- `server/swarm/prompts.py`, `server/swarm/spec.py` (chief knobs 128–135), `config.py:33`
- `web/src/app/page.js`, `web/src/components/{Pages,Details,Performance,System}.js`,
  `web/src/components/useSwarm.js`, `web/src/lib/{api,live}.mjs`
- Fixtures: `server/tests/fixtures/claude.jsonl` (result `usage`, `duration_api_ms`),
  `codex.jsonl` (`turn.completed.usage`), `hermes_usage.json`, `opencode.jsonl` (`step_finish.tokens`)

External: none. Claude result field names are taken from the recorded fixture, not from
Anthropic's documentation.

## 7. Before/after: merged sinks #1–#3 (t_2f40caa9)

Read-only. Existing `runs` and `run_usage` rows only, via one READ ONLY session. No code or
spec changed. Claude only; the 14-day window.

Cutoffs are commit times, not service restart times, which the DB does not record:

- Sink #1, chief resume on measured context: `d5ed8cb` 2026-12-01 00:57:41 UTC
- Sink #2, worker autocompact 100k: `de0670d` 01:01:11 UTC
- Sink #3, review autocompact 100k: `b18bd49` 01:04:40 UTC

I used the earliest cutoff (00:57:41 UTC) for every group. Only 9 Claude runs started after it, in about
7 minutes.

| kind / model | side | session | runs | with usage | avg total tokens | avg input side (in + cache r/w) |
|---|---|---|---|---|---|---|
| chief / sonnet-5-5 | before | fresh | 16 | 16 | 47,820 | 46,934 |
| chief / sonnet-5-5 | before | resumed | 19 | 19 | 60,190 | 59,257 |
| chief / sonnet-5-5 | after | fresh | 3 | 3 | 34,994 | 34,275 |
| chief / opus-5-5 | before | fresh | 38 | 4 | 154,595 | 152,943 |
| chief / opus-5-5 | before | resumed | 174 | 15 | 239,661 | 237,676 |
| chief / opus-5-5 | after | – | 0 | 0 | – | – |
| verify / haiku-5-5 | before | fresh | 87 | 27 | 136,853 | 133,464 |
| verify / haiku-5-5 | after | fresh | 3 | 3 | 82,109 | 80,250 |
| work / haiku-5-5 | before | fresh | 90 | 33 | 789,395 | 773,893 |
| work / haiku-5-5 | before | resumed | 71 | 6 | 149,390 | 147,192 |
| work / haiku-5-5 | after | fresh | 3 | 2 | 164,301 | 160,174 |

Findings:

- **Not a result yet.** The after-cutoff sample is 9 runs (3 chief, 3 verify, 3 work). No Opus chief
  run has happened since, and only 2 work runs have usage. The apparent drops (chief sonnet ~48k → ~35k, verify
  ~137k → ~82k, work ~789k → ~164k) are too small in n and come from different run mixes. Do not cite them as savings.
- **Chief per-tick, the largest sink.** The pre-change record shows resumed Opus ticks at ~240k against
  fresh at ~155k (both averages, and the fresh sample has only 4 usage rows). The sink #1 effect is
  still unmeasured. Re-run once there are at least 20 post-cutoff chief ticks with usage.
- **Work skew.** The fresh work average (789k) is dominated by a few very large runs. Use p50 from the
  report (512k over 7 days) rather than averages for comparison.
- **Attribution gap.** The DB does not record which autocompact window or `max_session_turns` a run
  used, so runs can only be split by time. A per-run setting column would make this check exact.

## 8. Non-Claude providers: still unmeasured (blind spot)

Still a blind spot. Over the last 14 days, 353 non-Claude runs were recorded, and **0** have a
`run_usage` row: agy 152, codex 88, opencode 59, grok 31, pi 18, hermes 5. This matches the
`token-sinks-rerank.md` blind-spot note.

New detail: `events` rows for these harnesses do contain payloads that match `%usage%` (agy 131,
codex 167, grok 122, opencode 76, pi 41, hermes 3 runs' events). So the raw data is captured, but
the usage is never aggregated into `run_usage`. I did not verify that those payloads carry token counts.
The fix is an adapter-to-`run_usage` write for these harnesses, followed by a fresh run of
each to confirm the counts appear.

Sources: `scripts/metrics_report.py`, `server/swarm/store/migrations/004_metrics.sql`, `005_turn_usage.sql`,
`docs/research/token-sinks-rerank.md`, and the read-only DB queries above (scratch scripts in `/tmp`, not committed).

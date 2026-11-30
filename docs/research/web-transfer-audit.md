<!-- ABOUTME: Audit of dashboard transfer bytes and lag (web/ static export, server/swarm api.py + serve.py). -->
# Web transfer and lag audit

Scope: `web/` (Next.js static export), `server/swarm/api.py`, `server/swarm/serve.py`, plus the
store queries and runner clips they depend on. No UI, UX, or styling changes are proposed.

## Method

- Built the export locally with `npm ci && npm run build` (Next 15.5.12). Sizes below are from `web/out`.
  Gzip is `gzip -9`, brotli is `brotli -q 11`.
- Probed the real static route in-process with FastAPI `TestClient` (FastAPI 0.165.0,
  Starlette 1.10.0, uvicorn 0.55.0 in a scratch venv under /tmp, not in the repo). The probe is
  `/tmp/swarm-audit-measure/probe_static.py` and was not committed.
- Re-encoded the 3.4 MB background PNG and the three TTFs with `cwebp` and `fontTools` (WOFF2) to get real sizes.
- **Not measured:** live API payloads. The running control plane and its database belong to the
  live swarm, so I did not query them. Every API byte figure below is an estimate from the SQL and
  serializer and is labeled as one. Measure before and after with the command in "Measure next".

## Current bundle (web/out, measured)

| Asset | Raw | gzip -9 | brotli q11 | Notes |
|---|---:|---:|---:|---|
| `chunks/framework-372c…js` | 181.6 KB | 57.6 KB | 49.0 KB | React + react-dom |
| `chunks/4bd1b696-c023…js` | 173.0 KB | 54.3 KB | 46.7 KB | Next app-router runtime (shared) |
| `chunks/255-54d3…js` | 172.7 KB | 46.1 KB | 37.8 KB | Next app-router runtime (shared) |
| `chunks/main-8ecf…js` | 127.6 KB | 36.7 KB | 31.4 KB | Next client bootstrap |
| `chunks/polyfills-4237…js` | 112.6 KB | 39.4 KB | 35.2 KB | `noModule`: modern browsers skip it (0 bytes) |
| `chunks/app/page-eba9…js` | 80.3 KB | 21.5 KB | 18.7 KB | All dashboard code |
| other small chunks | ~8 KB | ~3 KB | ~2.5 KB | |
| `_next/static/css/…css` | 17.5 KB | 4.5 KB | | |
| `index.html` | 7.9 KB | 2.6 KB | | Inlines RSC payload |
| `fonts/Geist.ttf` | 126.0 KB | 58.9 KB (gz) | WOFF2 45.3 KB | Uncompressed TTF |
| `fonts/JetBrainsMono-Variable.ttf` | 303.1 KB | 147.1 KB (gz) | WOFF2 113.6 KB | |
| `fonts/JetBrainsMono-Italic-Variable.ttf` | 308.9 KB | | WOFF2 122.5 KB | Only fetched when an italic run renders |
| `halftone-sunset.png` | **3,379 KB** | | WebP q70 277 KB, q45 189 KB, lossless 2,298 KB | Background of every page |

Notes on the table: the JS sum that a modern browser downloads is about 742 KB raw, about 219 KB gzip,
or about 186 KB brotli. The `noModule` polyfills are excluded because modern browsers do not fetch them.

## Measured server behavior (TestClient against the real `build_app`)

| Check | Result | Where |
|---|---|---|
| Compression on any response | **None.** Requests with `Accept-Encoding: gzip, br` get identity bodies | `server/swarm/main.py:128-135` (only CORS and auth middleware are installed) |
| `/_next/static/...js` | `Cache-Control: public, max-age=31536000, immutable`, ETag present | `api.py:890-895` (good) |
| `/halftone-sunset.png`, `/fonts/*.ttf`, `/icons/*` | `Cache-Control: no-cache`, ETag present | `api.py:890-895` |
| `If-None-Match` revalidation | **Always 200 with the full body.** Starlette `FileResponse` does not answer 304 | `api.py:944-958` |
| `/` (index.html) | `no-cache`, ETag present, full 7.9 KB body returned on every revalidation | `api.py:890-895, 944-958` |
| API JSON (`/api/*`) | No ETag, no `Cache-Control`, no compression | `api.py` (no response headers set) |

Result: on every full page load or reload, the browser re-downloads about **3.8 MB** (halftone 3,379 KB,
fonts 429 KB, index.html 8 KB) because nothing revalidates successfully. JS and CSS are immutable and
are not re-downloaded.

## Findings, ranked by estimated savings

Savings are estimates unless marked measured. "Effort" is S (under half a day), M, or L.

### 1. Static assets are never revalidated (304 missing, `no-cache` on binaries) — S
- **Where:** `server/swarm/api.py:890-895` (`_cache_headers`), `api.py:944-958` (`FileResponse` route).
- **Measured:** `If-None-Match` returns 200 with the full body for halftone, fonts, icons, and index.html.
- **Saving:** about **3.8 MB per full page load** on repeat visits, down to a few KB (about -99%). Measured bytes.
- **Fix:** answer `If-None-Match` with 304 (a small handler, or Starlette's `StaticFiles`, which handles
  conditional requests). Give `/fonts/`, `/icons/`, and the PNG a `max-age` (for example one day) with
  revalidation, or give them hashed names so they can be immutable like `_next/static`.

### 2. No HTTP compression anywhere — S
- **Where:** `server/swarm/main.py:128-135`, `server/swarm/serve.py:91-98` (uvicorn config, no compression).
- **Measured:** the JS payload is 742 KB raw and about 219 KB gzip (about -70%), or about 186 KB brotli (about -75%).
  The 7.9 KB HTML is 2.6 KB gzip.
- **Estimated:** `/api/*` JSON compresses roughly 5 to 10x because keys repeat. That is the estimate; measure it.
- **Fix:** add `GZipMiddleware(minimum_size=500)` to `main.py`, or pre-compress `web/out` to `.br`/`.gz` at
  build time and serve them. Do not put compression on `/api/ws`. uvicorn already offers
  `permessage-deflate` on the WebSocket when its `websockets` implementation is installed (`uvicorn/config.py:210`, default `True`; `uvicorn[standard]` pulls it in), so only HTTP needs this.

### 3. The 3.38 MB background PNG is loaded on every page — S (needs your sign-off)
- **Where:** `web/public/halftone-sunset.png` (3,379,410 bytes, 1584×993 RGB), used by
  `web/src/app/herdr.css:59-67` as a `fixed` background under a 90–94% black gradient.
- **Measured:** WebP q70 is 277 KB (-92%). WebP q45 is 189 KB. Lossless WebP is 2.3 MB (-32%).
- **Saving:** about 3.1 MB per cold load at q70. Combined with finding 1, this also stops the per-reload re-download.
- **Caveat:** this is an asset re-encode, not a style change, but pixels change. I have not compared the
  output visually. Before shipping, compare side by side at 100% and against the actual overlay. If you
  reject any lossy change, use the lossless path (about -32%).
- **Also:** `background-attachment: fixed` (`herdr.css:66`) on a large image forces a repaint of the
  image layer on scroll. Measure scroll jank before touching it.

### 4. Board poll `/api/projects/{id}` every 8 s plus a full refetch on every board event — M
- **Where:** `web/src/app/page.js:115` (`refreshMs: 8000`), `web/src/components/useSwarm.js:38-42` (interval),
  `useSwarm.js:91-92` (400 ms debounce into `reloadAll`), `useSwarm.js:97` (refetch on tab show),
  `server/swarm/api.py:450-479` (`get_project`).
- **What the response contains (estimate):**
  - `tasks`: `SELECT *` (`store/db.py:277-282`). Every task, forever, including `description`,
    `summary`, and `review_notes`. This is the largest part and grows with history. Unbounded.
  - `spec_yaml` (`api.py:465`): up to 200 KB by the schema limit. Only the spec editor needs it.
  - `messages`: 50 full bodies (`api.py:475`). `recent_runs`: 50 rows, prompt excluded (`api.py:474`, good).
  - `agent_roles` (`api.py:456`, `store/db.py:481-499`): an aggregate over **all** runs of the project on every poll.
- **Estimate:** about 50 to 200 KB per response for a project with 200 tasks and 50 runs (assumed sizes).
  At 7.5 polls per minute that is roughly 0.4 to 1.5 MB per minute, per open tab, while idle, before any event.
- **Fix, in order:**
  1. Stop polling when the WebSocket is live. Keep the 8 s poll only as a fallback while `live` is false.
     (The socket already drives `reloadAll`.)
  2. Drop `spec_yaml` and task `description`/`review_notes` from the board payload. Load them from `/tasks/{id}`
     and the spec endpoint, which already exist.
  3. Return only active tasks plus the last N done, or paginate.
  4. Add an ETag (hash of the JSON) and answer `If-None-Match` with 304. Most idle polls then cost a few hundred bytes.
- **Saving:** about 80 to 95% of board bytes on idle tabs (estimate).

### 5. Views seed with unfiltered event history — M
These send bulky kinds (`tool_result` up to 4,000 chars, `thinking`, `tool_call`, `raw`) and throw most of
them away on the client. The Home seed already does this right (`page.js:123`, `exclude=...`).
- **Logs page:** `web/src/components/Pages.js:119` requests `/events?limit=600` with no kind filter. The default
  "lifecycle" mode keeps about 20 kinds, so most of the 600 events are discarded. Also re-requested on every mount.
- **Agent view:** `web/src/components/Details.js:59` requests `limit=200` with no kind filter, then drops
  text, thinking, tool_call, tool_result, raw, usage, and session on the client (`Details.js:60`).
- **Run view:** `web/src/components/Details.js:117` requests `limit=2000`, no `exclude`. Worst case is
  about 2000 × 4 KB ≈ 8 MB. Typical is much less.
- **Fix:** pass a per-view `kinds=` list (the endpoint already accepts `kinds`, `api.py:649-675`), and use
  `after=<lastSeenId>` for tails and reconnects. The reconnect path currently has no backfill, so a gap is
  possible after a socket drop. `after` fixes both the bytes and the gap.
- **Saving:** 60 to 95% of seed bytes for these views (estimate).

### 6. Server clips tool output at 4,000 chars; the UI shows 220 to 600 — S
- **Where:** `server/swarm/adapters/base.py:103-105` (`clip` default 4000), used for tool results in
  `adapters/claude.py:61-66` and others. Display limits: `web/src/components/Sessions.js:36,39` (600),
  `Sessions.js:31` (thinking, 280), `web/src/lib/format.mjs:77` (logs, 220).
- **Saving:** on the transcript endpoint (15 runs × up to 600 events), tool-result bytes drop about 85% if the
  endpoint clips to 600 on the wire (estimate). Clip the **response** and keep the full text in Postgres,
  so history stays intact.
- **Caution:** `Prompt` (`Sessions.js:21`) shows 8 lines, but the transcript still sends the full `run.prompt`.
  Send a preview and fetch the full prompt on expand (`/runs/{id}`). Saves a few KB per run (estimate).

### 7. The WebSocket is not scoped to a project — S
- **Where:** `web/src/lib/live.mjs:13-17` builds `/api/ws` with no `project_id`. The server already accepts
  one (`server/swarm/api.py:713`, `subscribe(project_id)` at `api.py:729`). The client then filters
  per project in `web/src/components/useSwarm.js:89`.
- **Effect:** every tab receives every project's events, including `raw` (up to 500 per run × 2 KB,
  `runner.py:26,249-251`), `stderr`, `usage`, `session`, and `tool_result`. The client drops most of them
  after they have crossed the wire.
- **Fix:** send `?project_id=` on project views. Keep the unscoped socket only for `LogsPage` (`Pages.js:119`).
- **Saving:** proportional to the number of other projects and their raw volume (estimate). Compressed on
  the wire, so the win is smaller than the raw count suggests.

### 8. Polling that duplicates the WebSocket — S
Each of these runs on its own interval whether or not the socket is connected:
- `page.js:89` `/projects` every 10 s
- `page.js:90` `/quota` every 30 s
- `Pages.js:41` `/quota` every 15 s
- `Performance.js:24` `/audit?limit=200` every 10 s
- `Performance.js:61` `/performance` every 30 s (the server reads 1,000 audit rows per call, `api.py:843-846`)
- `System.js:13` `/system/access` every 10 s
- `Details.js:169` `/tasks/{id}` every 5 s
- `useSwarm.js:38-42` is the shared mechanism.

- **Fix:** make the interval a fallback (60 s or more) when `live` is true. Keep the cheap event-driven refetch.
- **Saving:** about 75 to 85% of idle request count on the board view (estimate).

### 9. N+1 and full-row reads in `/api/projects` — S (server CPU and DB I/O, not wire)
- **Where:** `api.py:431-443`. For each project it runs `list_tasks` (`SELECT *`, `store/db.py:277`) just to
  count by status, and `active_runs` (`store/db.py:346-353`, `SELECT *`) just to count. `active_runs`
  returns `prompt` and `instructions` in full, which can be several KB per run.
- **Fix:** one `GROUP BY status` count query, and `SELECT count(*)` for active runs. The response stays the same.
- **Saving:** wire bytes unchanged. Large DB-side saving, and it removes a lag source because this endpoint
  runs every 10 s and on every board event.

### 10. Per-poll aggregate over all runs — S/M
- **Where:** `store/db.py:481-499` (`agent_roles`) runs on every `/api/projects/{id}` call. It scans every run
  of the project. Cost grows with history even though the response does not.
- **Fix:** keep per-agent role counters updated on run insert, or cap the window.

### 11. Redundant board fetch in TaskView — S
- **Where:** `web/src/components/Details.js:147` fetches the whole project board only to show
  `board.id` and the project's agents, while `page.js:115` already holds that board.
- **Fix:** pass the board down, or fetch a small project summary instead.

### 12. `/api/stream` (SSE) is dead code — S (cleanup)
- **Where:** `api.py:678-711`. The dashboard moved to the WebSocket (`live.mjs:1-2`), and nothing in `web/src`
  or `ctl.py` calls `/api/stream`. Remove it, or keep it for external consumers. No wire savings.

### 13. Framework weight: Next app-router runtime for a single client page — L
- **Where:** `web/next.config.mjs`, `web/src/app/page.js` (one route, all `'use client'`, hash routing).
- **Effect:** about 346 KB raw (about 100 KB gzip) is Next app-router runtime and RSC plumbing. Hash routing
  and `index.txt` (3.2 KB) do not need it.
- **Fix option:** build the same components as a static SPA (Vite or a plain React bundle). Estimated -80 to
  -120 KB gzip. The rendered DOM and CSS would be unchanged, so this is not a UI change. Measure after.
- **Effort:** L. Do this after 1 to 7.

### 14. Fonts are uncompressed TTF — S
- **Where:** `web/src/app/herdr.css:4-6` (`src: url('/fonts/*.ttf') format('truetype')`).
- **Measured:** WOFF2 of the full font: Geist 126 KB → 45 KB, JetBrains Mono 303 KB → 114 KB, italic
  309 KB → 122 KB. A Latin subset is smaller again (23 KB and 52 KB for the first two, measured with
  `pyftsubset`), but check the box-drawing and icon glyphs before subsetting.
- **Saving:** about 270 KB per cold load, lossless (measured). Combine with finding 1 so repeat visits are free.

### 15. Smaller items
- `api.py:914-944` (audit middleware) and `main.py:128` (auth middleware) are HTTP `@app.middleware("http")`
  (BaseHTTPMiddleware). That adds a task and a body copy per request. Converting to pure ASGI middleware is a
  small CPU win (estimate, unmeasured).
- `api.py` JSON responses use FastAPI's default serializer. `orjson` would cut serialization CPU, with no wire change.
- `/api/audit/view` (`page.js:104`) is a POST on every route change. It is cheap, but it writes an audit row each time.
- `ProjectView`/`Sessions` re-merge up to 3,000 in-memory events on every 200 ms batch (`useSwarm.js:52-74`,
  `Sessions.js:77-79`). This is CPU lag, not bytes. Memoize per-run merges.

## Already good (keep)

- One shared WebSocket per tab (`live.mjs`), so browser HTTP connection limits are not exhausted.
- Immutable caching for hashed `_next/static/*` (`api.py:893-894`).
- `list_runs` excludes `prompt` and `instructions` (`store/db.py:355-374`). `active_runs` on the board
  strips them after fetching (`api.py:468-473`), so the DB still reads them.
- Board seed excludes bulky kinds (`page.js:123`), and transcripts merge with `last_event_id` (`api.py:617`,
  `agents.mjs`) so the live stream appends and never refetches.
- Client batches renders at 200 ms (`live.mjs:68-78`).

## Estimated totals

| Scenario | Now (measured or estimated) | After findings 1–3, 14 (static only) | After 1–8 (full wave 1–2) |
|---|---:|---:|---:|
| Cold first load, static only | ~4.6 MB (measured) | ~0.7 MB | ~0.7 MB |
| Repeat full reload, static only | ~3.8 MB (measured) | ~few KB | ~few KB |
| Idle board tab, per minute, API | ~0.4–1.5 MB (estimate) | same | ~0.05–0.2 MB (estimate) |
| Logs page open, seed | up to ~600 events incl. output (estimate) | same | ~tens of KB (estimate) |

## Recommendation

1. **Wave 1 (S, this week):** finding 1 (304 and caching), finding 2 (gzip), finding 14 (WOFF2), finding 6 (wire clip),
   finding 7 (scoped WebSocket). These cut the most bytes for the least risk and need no UI change.
2. **Wave 2 (M):** findings 4, 5, 8, 9, 10. Slim the board payload, filter seeds by kind, make polling a
   fallback, and fix the N+1.
3. **Needs your decision:** finding 3 (re-encode the halftone). It is the single biggest asset, but it is a
   pixel change. Tell me whether to ship q70 WebP after a side-by-side check, or lossless only.
4. **Later (L):** finding 13 (framework swap), only if waves 1–2 do not get the cold load where you want it.

## Measure next (so savings are real)

- Capture bytes per endpoint from the live server: `curl -s -o /dev/null -w '%{size_download} %{time_total}\n' -H 'Authorization: ...' http://127.0.0.1:<port>/api/projects/<id>`.
  Run it on the board and transcript endpoints before and after each wave.
- Add a `Server-Timing` or access-log line with response bytes and handler time, so bytes per route are
  tracked continuously.
- In the browser, record transfer size per page load from `performance.getEntriesByType('resource')`.

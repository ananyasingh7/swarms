# Compat audit: token work on main vs in-flight projects

Re-audited against **`main` at `c3f9bf8`** (2026-11-29 23:12 -0500). The earlier version of this doc audited the queued branches at `59aaaa6`; everything it listed has since merged. Where a finding changed, the section below says so.

Scope: schema, legacy rows, resume, merges, and cached dashboard clients. Read-only prod queries only (counts and names, never spec or prompt contents). No prod writes. Poker was not touched, per the human's instruction. Where a live test is needed, use a throwaway project (see the checklist).

## Verdict

**Do not restart the control plane until B1 is handled.** Two things make this urgent:

1. **The live service is still on pre-token code.** PID 4421 (`swarm.serve`) started Nov 28 22:14, before the first token commit (`f4082d8`, Nov 29 22:10). Prod still has migrations `001–003` and no `run_usage` table (read-only query).
2. **Any restart loads main, and nothing stops it.** `~/swarm` (the service's working directory) is at `c3f9bf8`. The launchd agent `dev.swarm.control-plane` has `KeepAlive=true` and `RunAtLoad=true`. A crash, a manual restart, or the install script all start main with no further human step. The first start on main will:
   - **isolate every project that lacks `policy.isolate_harness`** (B1). All six current projects lack the key;
   - apply migration `004`;
   - change chief cadence defaults for every project (B9);
   - pass an explicit reasoning effort to every run (B8).

Fixing B1 is the first action. Set `isolate_harness` for any project that needs MCP, skills, subagents, or web search, or change the default before the next start. Poker is in that group, but the human asked that its state not be touched. That decision belongs to the human (checklist step 1).

Also a data-loss risk for stale tabs: B7 (old spec editor can save example YAML over a live spec).

## Status of the earlier findings

| ID | Old status | Status on `c3f9bf8` |
|---|---|---|
| **B1** | Breaking | **Open, urgent.** `spec.py:192` is still `isolate_harness: bool = True`. There is no spec backfill (grep: the key is only read in `dispatcher.py:776,882`). |
| **B2** | Queue branches conflict | **Resolved, obsolete.** The branches were merged in order into main. The conflicts described were between the pre-merge branches, not main. |
| **B3** | `record_run_usage` outside try | **Fixed in `57a3d5d`.** `runner.py:339–342` now wraps the write in `try`/`except` with `logger.exception`. It logs but does not emit an event, which the project's "no silent failures" rule would expect. Minor follow-up. |
| B4 | Resume unverified | Open (live test needed). |
| B5 | Same-URL static assets cached 24h | Open. Unchanged in `c3f9bf8`. |
| B6 | Restart kills active runs | Open (operational). |
| B7 | new | **Open, breaking for stale tabs.** See below. |
| B8 | new | Behavior change, not breaking. |
| B9 | new | Behavior change, not breaking. |

Commits merged since `59aaaa6` (all verified present on main): `f4082d8` isolation; `9831327`/`9544c25` gzip and 304; `c898798`/`b876dcf` kinds and `after=`; `de91cd5`/`8d440e2`/`37cd01f` run_usage and migration 004; `640ac0c`/`1d7206b` chief cadence; `8ba5e3a`/`136a8fb` board payload and ETag; `91a47c4`/`61256ea` reasoning effort; `57a3d5d` run_usage guard.

## Breaking and risky items

### B1 (urgent, breaking): isolation default flips existing projects on the next start

- `Policy.isolate_harness` defaults to `True` (`spec.py:192`). Stored specs without the key get `True` through `spec_of()` → `ProjectSpec.model_validate`.
- Isolation removes, for the affected harnesses: MCP servers, slash commands, Claude's `Agent`/`Task` subagents, Hermes toolsets beyond `terminal,file,todo`, Grok memory/subagents/web search, and for Codex everything in `config.toml` except `model`, `model_reasoning_effort`, and `model_auto_compact_token_limit`. Web search is kept only for researcher tasks.
- Evidence (read-only, snapshot 2026-11-29): all six projects lack the key. Poker's worker runs made 20 `web_search` calls (codex) and 70 `search_web` calls (agy). Poker's agents are `kind=member`, so they don't get the researcher exemption. No tool call in any project's events is named `mcp__*`, `Skill`, `Task`, or `Agent`, so MCP and subagent removal has little observed effect. The web-search loss is the real exposure, for codex only: agy's isolation adds only `--disable-slash-commands`.
- **Fix options (pick one before the next start):**
  - (a) Change the default to `False` and opt new projects in. Smallest change, no data rewrite. Token savings then come only from projects that opt in.
  - (b) One-time backfill: write `policy.isolate_harness` into existing spec JSON for each project, then keep the default `True`. This rewrites six spec rows. Acceptable, but it is a data change and needs human sign-off.
  - Either way, poker's policy is the human's call. I did not change it.

### B7 (breaking for stale tabs): old spec editor can overwrite a live spec

- `8ba5e3a` removed `spec_yaml` from `GET /projects/{id}` (`api.py` `get_project` now returns the view without it). The new spec is served from `GET /projects/{id}/spec`, which new web code uses.
- Old bundles read `existing.data?.spec_yaml` in `SpecEditor` (`Pages.js:162` before `8ba5e3a`). The editor is opened for existing projects from `page.js` without `initialYaml`, so the field is the only source. With it missing, the editor keeps `EXAMPLE` (`Pages.js:159`), and Save sends `PUT /projects/{id}/spec` with that example YAML. That overwrites the live spec.
- Window: a tab that loaded the pre-`8ba5e3a` bundle before the restart, then opens "edit spec" and saves. Browsers that reload pick up the new bundle, which is safe.
- **Fix:** keep `spec_yaml` in the board payload, at least until no old bundles remain. It's a small field. Alternatively, reject a `PUT` whose YAML equals the example. Keeping the field is simpler.

### B8 (behavior): explicit reasoning effort on every run

- `91a47c4`: each run now gets an effort from its tier: cheap and standard → `low`, strong → `medium`, frontier → `high`, and chiefs and verifiers never go below `medium`. Overrides come from `swarm.yaml`.
- Applies to existing projects on the next start. Expect lower reasoning on cheap and standard tiers.
- CLI flags exist in the installed versions: claude `--effort` (verified in `--help`), grok `--reasoning-effort` (verified, alias `--effort`), codex `-c model_reasoning_effort=` (existing mechanism). Not live-tested.

### B9 (behavior): chief cadence defaults changed

- `640ac0c`: `heartbeat_minutes` 10→20, `max_session_turns` 6→3, `routine_wake_minutes` 5→15. Pydantic defaults, so any project whose spec doesn't set them changes on the next start. Chiefs now start fresh sessions every 3 turns.
- Not a compat break. It changes how often the chief resumes and how much context it carries. Confirm that's what you want for in-flight projects.

### B5 (behavior): same-URL static assets cached for 24h

- Fonts, icons, and images get `max-age=86400, must-revalidate`. The root assets (`halftone-sunset.png`, `icon.svg`, `cursor.svg`) sit at fixed URLs, so a same-URL replacement can show stale for up to 24h. This touches styling, which you asked to keep stable.
- Fix: hash the filenames of root assets when they change, or keep them `no-cache`.

### B6 (operational): restart kills active runs

- `Dispatcher.recover()` marks active runs `killed`, requeues their tasks, and drops the in-progress turn. Six runs are active right now, all in project `swarm` (1 agy, 5 claude). The run that `recover()` kills keeps its `session_id`, so the next attempt can resume it.

### B4 (unverified): resume under isolation

See Check 3. Needs a live resume on a throwaway project.

## Audit by check

### 1. Migrations: additive, idempotent, run at startup

- `Store.migrate()` runs on connect. It applies each `*.sql` not in `schema_migrations`, in one transaction under advisory lock `7101`.
- `004_metrics.sql` (on main) creates `run_usage` and adds two nullable columns to `runs` with no default. On PG16 that's catalog-only, with no table rewrite. It is not `IF NOT EXISTS`, which is fine because `schema_migrations` guards it.
- **Verified on `c3f9bf8`** in a scratch DB with legacy 001–003 schema and two legacy runs. The md5 over the legacy run columns is identical before and after `004`. A second startup is a no-op. Legacy runs have no `run_usage` row.
- **Rollback is safe.** The old code on the migrated schema works: `get_run` returns the new columns as extra keys, and nothing selects them.
- Prod is still at `001–003`. Migration `004` runs on the first start on main. The `ALTER` takes a brief lock on `runs` (about 5.9 MB), so restart with no active runs.

### 2. Old runs and tasks without usage rows

- `run_usage` is read nowhere on main or in any branch. Existing views render unchanged.
- Run JSON gains `dispatched_at` and `first_output_at`, `null` for old runs. Old dashboard code reads by key, so the extra keys are inert.
- **Rule for future readers:** `LEFT JOIN run_usage`, treat a missing row as unknown rather than zero, and exclude `first_output_at IS NULL` from latency metrics.

### 3. Resume under the old system prompt

- **Claude:** Claude Code 2.1.332 defaults `--system-prompt-snapshot` to `on`. Per its help text, a resumed conversation reuses the system prompt recorded at its first request, "even when a later launch passes different text". Old sessions keep the old prompt, so nothing breaks. **Consequence for the token goal:** resumed sessions don't get the smaller prefix. Savings show up in fresh sessions and after compaction.
- Unverified for claude: `--disallowedTools Agent,Task` on a transcript already containing `Agent`/`Task` calls.
- **Codex:** `codex exec resume --help` lists `--ignore-user-config`. Per the help text it skips only `config.toml`, and auth still uses `CODEX_HOME`, so sessions are still read. Not live-tested.
- **Pi, Grok, Hermes, Agy:** resume argv unchanged. All isolation flags exist in the installed CLIs (verified with `--help`).
- **Non-claude prompt change:** harnesses without a system prompt never re-send instructions on resume (`compose_prompt`, pre-existing). Old transcripts keep old instructions. The continuing prompt repeats the goal but not the agent id, which the first turn already stated.
- **Missing or expired session:** no explicit fallback. `_task_session` skips `failed` runs, so a dead session becomes a fresh start only after one failed attempt. Whether that consumes `max_attempts_per_task` is unverified. Claude Code prunes transcripts after 30 days by default (`cleanupPeriodDays` is unset in this environment). Any project stopped longer than that will hit this on resume.

### 4. Worktrees and branches created before the change still merge

- `gitops.py`, `quota.py`, and `policy.py` are unchanged between `59aaaa6` and `c3f9bf8`, so the merge code is unchanged.
- Old worktrees and branches keep their names and layout.
- **Not demonstrated:** the three merge-path tests (`test_research_with_files_is_reviewed_and_merged`, `test_plan_build_verify_merge`, `test_delete_project_cleans_worktrees_and_run_artifacts`) fail on `c3f9bf8` in this sandbox, and they failed the same way on `59aaaa6`. A green merge path needs the live check (checklist step 10).

### 5. Dashboard clients with old cached JS

- **Old JS on new server:** the old JS sends no `If-None-Match`, so it gets `200` with a weak ETag. `index.html` stays `no-cache`. Hashed `_next/static` stays `immutable`. Safe, except B7.
- **New JS on old server:** `kinds=` and `after=` both exist on the server, so safe.
- **Board ETag (`8ba5e3a`):** `GET /projects/{id}` answers `304` only to matching `If-None-Match`. Old clients don't send one. Safe.
- **Board payload (`8ba5e3a`):** drops `spec_yaml` (B7) and task `description`/`review_notes` from the board. Old task views fetch `/tasks/{id}` and still get those fields. Only the spec editor breaks.
- **GZip:** applies to responses of at least 500 bytes for clients that send `Accept-Encoding: gzip`. `swarmctl` uses `urllib`, which doesn't send it. Browsers decode it.
- **SSE not buffered:** the code comment (`api.py` near the GZip middleware registration) says Starlette skips `text/event-stream`. I checked Starlette 1.10.0's source: `text/event-stream` is in its default excluded types. **Indirect test coverage only:** `test_api.py::test_sse_stream_delivers_events` streams `/api/stream` with httpx, which sends `Accept-Encoding` by default, and requires the event to arrive before the stream closes. No test asserts the response is uncompressed. Treat this as **untested as a header-level claim**.
- **Event kinds:** the web's `ALL_EVENT_KINDS` is a hand-copied list. It covers every event kind the server emits, based on a grep check. It is still a drift risk.
- **Pre-existing:** if a rebuild replaces `_next/static` chunks, a tab holding an old `index.html` can fail a lazy import until it reloads.

## Verification log

| Check | Result | Source |
|---|---|---|
| Main's commits all present | Pass | `git log 59aaaa6..main` |
| `isolate_harness` default and backfill | Default `True` at `spec.py:192`. No backfill. | `git show main:server/swarm/spec.py` and `git grep` |
| Live process vs main | Process 4421 started Nov 28 22:14. Prod DB has `001–003`, no `run_usage`. | `ps`, read-only `schema_migrations` query |
| `KeepAlive` on the service | `true`, so crashes restart from `~/swarm` (now main) | launchd plist |
| B3 fix | Present at `runner.py:339–342` in `57a3d5d` | `git show main:server/swarm/runner.py` |
| Migration check on `c3f9bf8` | Pass. Legacy md5 unchanged, second run no-op, old code works. | scratch DB `swarm_compat_mig`, scripts in `/tmp/compat-audit/scripts` |
| Full suite on `59aaaa6` (earlier) | 19 failed, 100 passed | scratch DB; `SWARM_TEST_DSN` patched in scratch copy |
| Full suite on `c3f9bf8` (scratch DB `swarm_compat_c3`) | **19 failed, 147 passed** | pytest run, 564s |
| Failing tests on `c3f9bf8` | Same flow and team timing family as on `59aaaa6`. Includes the three merge-path tests. | `/tmp/compat-audit/c3-tests.log` |
| `ruff check` and `ruff format --check` on `c3f9bf8` | Pass | scratch clone |
| Merge of my branch into main | `swarm/t_e59d5033` merges cleanly. The human's reported conflict is on `swarm/t_75cc72b3`, which is not this task's branch. | `git merge-tree` |
| Isolation flags in installed CLIs | Pass: claude 2.1.332, codex 0.172.0, pi, hermes, grok, agy | `--help` |
| Effort flags in installed CLIs | Pass: claude `--effort`, grok `--reasoning-effort` | `--help` |

The failing suite is timing-flaky under this machine's load. Failing tests wait on 30-second `drive()` timeouts while other agents run live CLIs. A failure needs a rerun before it's attributed to a change. The merge-path failures are reproducible on both `59aaaa6` and `c3f9bf8`, so they are pre-existing here, not new.

Earlier mistake, still relevant: my first baseline run used `main`'s `conftest.py`, which hard-codes the shared `swarm_test` database and drops its tables. That could have disrupted another agent's concurrent test run. Every later run used scratch databases, all dropped after use except `swarm_compat_c3`.

## Prod rollout checklist (against current main)

Target: `c3f9bf8` or later. Nothing here assumes a future merge. The revert target for rollback is the deployed merge commit. At present that is `c3f9bf8`.

**Before any restart (human decisions):**

1. **Decide B1.** Choose option (a) change the default to `False`, or (b) backfill `policy.isolate_harness` into existing specs. Poker's policy is the human's call. Do not touch it without the human saying so. Until B1 is decided, don't restart the service.
2. **Stop the auto-start-on-crash risk.** `KeepAlive=true` means a crash from `~/swarm` starts main, and B1 is live from that start. Either pin `~/swarm` to the last pre-token commit (the one PID 4421 is running; reflog shows `59aaaa6` landed Nov 28 22:26, after the start), or land the B1 fix first so main is safe to start. Pinning changes the prod checkout, so it needs the human's go-ahead.
3. **Fix B7.** Keep `spec_yaml` in the board payload. Without this, a stale tab can overwrite a live spec on the next restart. Also safe to do before deploy.
4. **Decide B8 and B9.** Confirm the new effort tiers and chief cadence defaults are wanted for existing projects. If not, set them per project.

**Deploy window:**

5. **Snapshot prod (read-only).** Record `schema_migrations`, row counts on `runs`, `events`, and `tasks`, and the active run count.
6. **Back up.** `pg_dump -Fc -d swarm -f <backup-dir>/swarm-pre-main.dump`, with the backup directory outside the repo.
7. **Drain.** Pause projects and wait until `SELECT count(*) FROM runs WHERE ended_at IS NULL;` returns `0`. Six runs are active now, all in `swarm`. B6 means a restart discards any in-progress turn.
8. **Deploy.** Run `./scripts/install-service.sh`. It runs `npm run build` first. Use the commit you intend to revert to if you need to roll back (`c3f9bf8` or later).

**Verify:**

9. **Migration applied.** `SELECT name FROM schema_migrations;` includes `004_metrics.sql`. Check the service log for startup errors. Row counts only grow, and the legacy-run md5 matches step 5.
10. **Merge path and resume, on a throwaway project.** Do not use poker. Create a tiny temp repo project (the `t_01e90740` staging branch has no commits to reuse, so create one). Run a claude resume, a codex resume, and a merge. Check `runs.argv` for `--strict-mcp-config` (claude) and `--ignore-user-config` (codex) when isolation is on, and confirm `merged` appears in events.
11. **Dashboard.** Hard reload. `curl -sI` the index and confirm `ETag`. Repeat with `If-None-Match` and confirm `304`. Open the spec editor on the throwaway project and confirm it shows the real YAML.
12. **Usage rows.** After one completed run, `SELECT * FROM run_usage ORDER BY created_at DESC LIMIT 3;` shows a row. Legacy runs still have none.
13. **Events.** No unexpected `orphaned by control plane restart` beyond the step-7 drain.

**Rollback:**

14. Revert the deployed merge: `git revert -m 1 <merge-commit>` (currently `c3f9bf8`), then `./scripts/install-service.sh`. No DB rollback is needed. The old code runs on the migrated schema (verified in Check 1).

## Unverified (needs a live check on the throwaway project)

- Claude `--resume` on a transcript containing `Agent`/`Task` calls, under `--disallowedTools`.
- Codex `exec resume` under `--ignore-user-config`, end to end.
- Codex non-researcher `web_search` after isolation (whether the tool survives without the user's setting).
- Codex `features` (`unified_exec`, `shell_snapshot`, `apply_patch_freeform`, `js_repl`) and `shell_environment_policy.set`, which isolation drops.
- Whether a failed resume consumes an attempt in `max_attempts_per_task`.
- Whether the SSE stream is uncompressed on the wire (header-level claim; untested).
- Whether reasoning effort `low` changes task success rates for cheap and standard tiers.

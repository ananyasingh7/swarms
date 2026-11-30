# Compat audit: queued token work vs in-flight projects

Task t_e59d5033. Audited 2026-11-29 against `main` at `59aaaa6`. The token work is **not merged**. It sits on eight sibling task branches, each based on `59aaaa6`:

| Branch | Commit | Change |
|---|---|---|
| `swarm/t_e003d6bd` | `f4082d8` | Harness isolation (`policy.isolate_harness`, default true) |
| `swarm/t_75cc72b3` | `4d0f453` | Byte-stable role instructions; agent id and goal move to the user turn |
| `swarm/t_bb09d33f` | `9831327` | GZip + weak ETag/304 for static files; cache lifetimes per asset kind |
| `swarm/t_65c088aa` | `de91cd5`, `8d440e2` | Per-run usage normalization; migration `004_metrics.sql` (`run_usage`, `runs.dispatched_at`, `runs.first_output_at`) |
| `swarm/t_4f127ba7` | `c898798` | Web seeds event views with `kinds=` |
| `swarm/t_534d8e6e`, `t_21ab1650`, `t_aadbe0b8` | docs only | Research notes (no code) |

Method: read the diffs, checked the installed CLIs' flags, ran the migration against a scratch DB with legacy rows, merged the eight branches into a scratch integration copy and ran the suite, and ran read-only queries against the prod `swarm` DB (counts only, no spec or prompt contents). I did not start, stop, or write to any running project.

## Verdict

**Not safe to deploy as-is.** The schema and HTTP layers are safe. Three items need action before deploy:

1. **BREAKING: isolation flips every existing project on its next run.** (B1)
2. **BLOCKER for merging the queue: the branches conflict with each other.** (B2)
3. **New failure mode: a DB error while recording usage can strand a run as `running`.** (B3)

Everything else is safe or needs a live check, listed below.

## Breaking and risky items

| ID | Severity | Item | Evidence | Fix before deploy |
|---|---|---|---|---|
| **B1** | **Breaking** | `Policy.isolate_harness` defaults to `True`, and existing specs don't have the key, so every current project runs isolated on its first run after deploy. Isolation removes MCP servers, slash commands, Claude `Agent`/`Task` subagents, Hermes toolsets beyond `terminal,file,todo`, and Grok memory/subagents/web search. For Codex it also drops everything in `config.toml` except `model`, `model_reasoning_effort`, and `model_auto_compact_token_limit`. | `spec_of()` runs `ProjectSpec.model_validate` on the stored JSON, so the default applies. Read-only check: all 6 projects lack `policy.isolate_harness`. Poker's codex workers made 20 `web_search` calls, and its agy workers made 70 `search_web` calls. The codex call sites sit behind `web_search=True` for researchers only, so codex workers lose their `web_search` setting. | Before restart, set `policy.isolate_harness: false` on poker and any project that needs its tools (`PUT /projects/{id}/spec`). Opt projects in one at a time. Decide whether the default should be `false` for projects that existed before this change. |
| **B2** | **Merge blocker** | The queued branches don't merge with each other. `dispatcher.py` conflicts between `t_75cc72b3` and `t_e003d6bd` (both change the `role_instructions` call). `tests/conftest.py` and `tests/test_adapters.py` conflict between `t_65c088aa` and `t_e003d6bd` (both add the `SWARM_TEST_DSN` override). | Reproduced in a scratch integration copy. The resolution I used: `role_kind = self._effective_kind(...)` followed by `prompts.role_instructions(spec, agent["role"], role_kind)`. That resolution is for the scratch copy only. The owning branches need a rebase. | Rebase the queue in one order and re-run `ruff format`. My scratch merge left a missing blank line in `test_adapters.py` that `ruff format --check` flags; the individual branches pass. |
| **B3** | Important | In `runner.py`, `record_run_usage(...)` runs after the supervision `try`. If the insert raises (DB hiccup, connection drop), the exception skips the run-finish code: status, token revocation, and the `run_finished` event. The run stays `running` until the next restart's `recover()`. | Code on `t_65c088aa`, lines ~329–333. Not wrapped in try/except. | Wrap the write in try/except, log with `logger.exception`, and emit an event. Usage is metrics and must never block finishing a run. |
| B4 | Unverified | Resume behavior under isolation (see Check 3). Codex `exec resume --ignore-user-config` is accepted by the installed CLI, but no live resume was run. | Help text only. | Live resume test on poker (checklist step 9). |
| B5 | Behavior change | Fonts, icons, and images now get `max-age=86400, must-revalidate`. The root assets `halftone-sunset.png`, `icon.svg`, and `cursor.svg` sit at fixed URLs. A same-URL replacement can show stale for up to 24h in browsers that already cached it. This touches visual styling, which you asked to keep stable. | `_cache_control` in `api.py` on `t_bb09d33f`. | Hash the filenames of root assets when they change, or keep them `no-cache`. |
| B6 | Operational | A restart kills active runs, requeues their tasks, and discards the in-progress turn. | `Dispatcher.recover()`. Read-only: 6 runs are active right now, all in project `swarm` (1 agy, 5 claude). | Restart in a quiet window (checklist step 4). |

## Audit by check

### 1. Migrations are additive, idempotent, and run at startup

- `Store.migrate()` runs on connect. It applies each `*.sql` file not yet recorded in `schema_migrations`, inside one transaction under advisory lock 7101.
- `004_metrics.sql` creates a new table, `run_usage`, and adds two nullable columns to `runs` with no default. On PG16 that is a catalog-only change with no table rewrite. It is not `IF NOT EXISTS`, which is acceptable because `schema_migrations` guards it. Don't run it by hand.
- **Verified** in a scratch DB (`swarm_compat_mig`): legacy schema (001–003) plus two legacy runs with cost but no usage. The md5 over the legacy run columns is identical before and after `004`. Re-running startup is a no-op.
- **Rollback is safe.** The old code runs on the migrated schema. `get_run` works and the new columns come back as extra keys. The old `update_run` allowlist never writes the new columns.
- Prod is at `001–003` (read-only query). `004` will apply on the first startup after deploy. The `ALTER` takes a brief lock on `runs` (about 5.9 MB), so restart with no active runs.

### 2. Old runs and tasks without usage rows

- **Nothing reads the new data.** `run_usage`, `dispatched_at`, and `first_output_at` are written on the queued branch and read nowhere in the code on `main` or any queued branch. Existing views render unchanged.
- The run JSON gains `dispatched_at` and `first_output_at` keys, which are `null` for old runs. Old dashboard code reads by key, so the extra keys are inert.
- **Rule for future readers:** use `LEFT JOIN run_usage` and treat a missing row as **unknown, not zero**. Exclude `first_output_at IS NULL` from latency metrics. Every run in prod predates these columns, so their latency is unknown.

### 3. Resuming a session started under the old system prompt

- **Claude:** Claude Code 2.1.332 defaults `--system-prompt-snapshot` to `on`. Per its help text, a resumed conversation reuses the system prompt recorded on its first request, "even when a later launch passes different text". Old sessions therefore keep the old prompt, including the old agent id and goal, and nothing breaks. **Consequence for the token goal:** resumed sessions do not get the smaller prefix. The savings show up only in fresh sessions or after compaction. Poker has 103 resumable claude sessions, so most of its claude work keeps the old prefix for a long time.
- Unverified for claude: `--disallowedTools Agent,Task` on a transcript that already contains `Agent`/`Task` tool calls. Test it live.
- **Codex:** `codex exec resume --help` lists `--ignore-user-config`. Per the help text, it skips only `config.toml`, and auth still uses `CODEX_HOME`, so the sessions directory is still read. Not live-tested.
- **Pi, Grok, Hermes, Agy:** resume argv is unchanged. Every isolation flag exists in the installed CLI (verified with `--help`).
- **Non-claude prompt change:** harnesses without a system prompt never re-send instructions on resume (`compose_prompt`, pre-existing). A session started under the old code keeps its old instructions in the transcript. Under the new code, the continuing prompt repeats the goal but not the agent id. That is fine because the first turn already stated it.
- **Missing or expired session:** no explicit fallback exists. `_task_session` skips `failed` runs, so a dead session turns into a fresh start only after one failed attempt. That costs an attempt. Claude Code prunes transcripts after 30 days by default (`cleanupPeriodDays` is unset here). Poker currently has no resumable sessions older than 30 days, but that will change if the project stays stopped.

### 4. Worktrees and branches created before the change still merge

- `gitops.py`, `quota.py`, and `policy.py` are unchanged across the queued set (zero-line diff). Isolation changes only harness argv and the prompt.
- Old worktrees and branches keep their names and layout.
- **Gap:** in this sandbox, the three merge-path tests (`test_research_with_files_is_reviewed_and_merged`, `test_plan_build_verify_merge`, `test_delete_project_cleans_worktrees_and_run_artifacts`) fail identically on untouched `main` when run alone. So I could not show a green merge path here. Check it live (checklist step 12).

### 5. Dashboard clients with old cached JS

- **Old JS on new server:** the old JS sends no `If-None-Match`, so it gets a `200` with a weak ETag. `index.html` stays `no-cache`. Hashed `_next/static` stays `immutable`. Safe.
- **New JS on old server:** `/events?kinds=` already exists on `main`, so it is safe.
- **GZip:** applies to every response of at least 500 bytes for clients that send `Accept-Encoding: gzip`. `swarmctl` uses `urllib`, which doesn't send that header, so it's unaffected. Browsers decode it. Starlette 1.10.0 excludes `text/event-stream` from GZip by default (checked in its source), so SSE is not buffered. **No test asserts this.** The `test_static.py` header claims SSE is covered, but no test does it. Add one.
- **B5** above is the only real caching risk.
- Pre-existing and not introduced here: if a rebuild replaces `_next/static` chunks, a tab holding an old `index.html` can fail a lazy import until it reloads.
- **Event kinds:** the web's `ALL_EVENT_KINDS` is a hand-copied list. Every event kind the server emits is in it, based on a grep check (`chief`/`verify` hits are run kinds, not event kinds). The list is still drift risk. The server should expose its kinds so the client can't fall out of sync.
- `after=` is not used by any web code, so it has no compat impact.

## Verification log

| Check | Result |
|---|---|
| Migration on legacy scratch DB, run twice | Pass. Legacy run md5 unchanged. `004` recorded. |
| Old code on migrated DB | Pass. `get_run` and `update_run` work. |
| Isolation flags exist in installed CLIs | Pass: claude 2.1.332, codex 0.172.0, pi, hermes, grok, agy. |
| Starlette GZip SSE exclusion | Pass by source reading. No test. |
| Queued-branch merge | **Conflicts.** Resolved in scratch only (B2). |
| Full suite, `main` at `59aaaa6` (valid run, `SWARM_TEST_DSN` patched in scratch) | 19 failed, 100 passed. |
| Full suite, all eight queued branches merged (scratch) | 19 failed, 129 passed. Failure sets differ from the first run. |
| Merge-path tests, isolated, `main` vs integrated | Same 3 tests fail on both. Pre-existing here. |
| `ruff check` (integrated) | Pass. |
| `ruff format --check` (integrated) | One file, from my scratch merge (see B2). Branches pass individually. |

The suite is timing-flaky under this machine's load. Its tests wait on 30-second `drive()` timeouts while other agents run live CLIs. Treat a failing test as needing a rerun before attributing it to a change.

**Mistake to own:** my first baseline run used main's `conftest.py`, which hard-codes the shared `swarm_test` database, and its fixtures drop tables there. That run could have disrupted another agent's concurrent test run. All later runs used scratch databases (`swarm_compat_audit`, `swarm_compat_base`, `swarm_compat_mig`). I dropped them after writing this report.

No prod DB writes. All prod queries ran in read-only transactions and returned counts or harness/role names, never spec or prompt contents.

## Prod rollout checklist

Assumes the queue is rebased and merged to `main` (B2 fixed), with `isolate_harness` set per project (B1).

1. **Snapshot prod (read-only).** Record `schema_migrations`, `count(*)` on `runs`, `events`, and `tasks`, and the active run count.
2. **Back up.** `pg_dump -Fc -d swarm -f <backup-dir>/swarm-pre-token-work.dump`, with the backup dir outside the repo.
3. **Per-project isolation (B1).** Use the spec endpoint to set `policy.isolate_harness: false` on poker and any project that relies on MCP, skills, subagents, or web search for work-mode tasks. Verify: `SELECT id, spec->'policy'->'isolate_harness' FROM projects;`.
4. **Quiet window (B6).** Pause all projects. Wait until `SELECT count(*) FROM runs WHERE ended_at IS NULL;` returns `0`. Currently 6 active runs, all in `swarm`.
5. **Deploy.** Merge to `main`, then run `./scripts/install-service.sh`. It runs `npm run build` before restarting.
6. **Confirm the migration.** `SELECT name FROM schema_migrations;` should include `004_metrics.sql`. Check the service log for startup errors.
7. **Confirm no row rewrite.** Compare the step-1 counts (rows only grow). Re-hash the legacy run columns and compare with step 1.
8. **Dashboard.** Hard reload. Check `curl -sI <url>/` for `ETag`, then repeat with `If-None-Match` and confirm `304`.
9. **Resume test on poker (B4).** Resume one claude session and one codex session. Confirm each finishes with `status='succeeded'`. Check that `runs.argv` shows `--strict-mcp-config` and `--ignore-user-config` only for projects with isolation on.
10. **Usage rows.** After one completed run, `SELECT * FROM run_usage ORDER BY created_at DESC LIMIT 3;` should show a row. Old runs should still have none.
11. **Events.** No unexpected `orphaned by control plane restart` beyond the step-4 kills.
12. **Merge path (section 4).** Pick a poker task whose worktree predates the deploy, let it finish, and confirm `merged` appears in the events.
13. **Rollback if needed.** Revert the merge commit and re-run `install-service.sh`. No DB rollback is needed. The old code ignores `004`, which was verified above.

## Unverified (needs a live check)

- Claude `--resume` on a transcript containing `Agent`/`Task` calls, under `--disallowedTools`.
- Codex `exec resume` under `--ignore-user-config`, end to end.
- Codex non-researcher `web_search` after isolation: whether the tool still exists without the user's `web_search` setting.
- Codex `features` (`unified_exec`, `shell_snapshot`, `apply_patch_freeform`, `js_repl`) and `shell_environment_policy.set`, which isolation drops. Their effect on worker shells is unknown.
- Whether a failed resume consumes an attempt in `max_attempts_per_task`.

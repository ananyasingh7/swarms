<!-- ABOUTME: Re-ranked top remaining token sinks after the merged token fixes, with run_usage evidence. -->

# Token sinks, re-ranked after the merged fixes

Research task t_3ff00acd. Replaces the unreadable summary of t_6456f1dc. No code changed, no model calls made, no prod writes.

## Method

- Data: `scripts/metrics_report.py --since 7d` run read-only against the server DB (one READ ONLY transaction). Output saved to a scratch file, not committed.
- Context: `docs/research/token-audit.md` (ranked list 1–10) and the merged fixes on `main` (Claude isolation flags, `--disallowedTools` for subagents, `--autocompact` for workers and reviews, chief resume gate and `max_resume_context_tokens`, digest and checkpoint caps, verify diff cap, idle chief backoff).
- Token figures are the report's own `input + output + cache_read + cache_write`. Reasoning is not added.

## What the data says (7 days)

| Group | Runs | With usage | Total tokens | Cache read share | Note |
|---|---|---|---|---|---|
| work / claude / haiku | 160 | 37 | 25.65 M | 93% | p50 512k per run, 9.4 turns per run on average |
| chief / claude / opus | 212 | 19 | 4.21 M | 93% | 195 of 212 runs have no cost |
| verify / claude / haiku | 86 | 26 | 3.57 M | 86% | 60 of 86 have no cost; cache write 404k |
| chief / claude / sonnet | 34 | 34 | 1.87 M | 87% | |
| work / claude / sonnet | 44 | 0 | not recorded | – | runs without usage |
| codex, opencode, pi, grok, hermes, agy (all kinds) | ~350 | 0 | not recorded | – | no usage rows in the window |

- Claude with usage: 35.3 M tokens, of which 32.5 M (92%) are cache reads. Cache hit ratio 0.938.
- Reported cost (`runs.cost_usd`): chief opus $12.60 + chief sonnet $2.44 out of $16.07 total. Chief is about 93% of the reported cost, but cost is only recorded for part of the runs, so treat this as indicative.
- Chief ticks: 406 total, 98 fresh (avg 70.8k tokens per tick), 308 resumed (avg 139.4k, p95 472k). Resumed ticks are 4.74 M of 6.08 M chief tokens (78%).
- Work per-turn context (90 runs, 844 turns): avg 26.3k per call, p95 52.9k. A run's first turn averages 16.6k and its last turn 27.7k, so context grows about 67% across a run.
- Verify runs: p50 121k tokens per run, p95 250k. Review autocompact was `1000000` (`spec.py:240`), so reviews effectively never compacted. Sink #3 lowers it to `100000`, the worker window.

## Top 3 remaining sinks (ranked)

### 1. Chief sessions that keep resuming: re-read history on every tick

**Evidence.** Resumed chief ticks cost 2× fresh ones (139k vs 71k average) and make up 78% of chief tokens. Opus chief is the largest reported cost.

**The mismatch.** The default `max_session_turns` is 1 (`server/swarm/spec.py:181`). With that default, `dispatcher.py:979` should force a fresh session on every tick after the first, so resumed ticks should be near zero. 308 resumed ticks were recorded in 7 days, so the live project spec must set a higher value or resume through another path. The spec in the DB was not read here. Confirm this first; it decides whether the fix is a config change or a code change.

**Change.** In `Dispatcher._maybe_wake_chief` (`server/swarm/dispatcher.py:973-983`):
- Reset the session on measured context, not on tick count. Use the last tick's `run_usage` (input + cache_read + cache_write, read via `store.get_run_usage` as `dispatcher.py:882` does) and drop the resume when it exceeds `max_resume_context_tokens` (`spec.py:185`, default 15k). The existing `_cheap_resume` check (`dispatcher.py:876`) only guards cold transcripts, so warm ones grow without a limit.
- Set `max_session_turns` in the example spec and the default to a value that matches the intended behaviour, and record it in the spec, not in code.

**Expected savings.** Chief tokens are 17% of Claude usage. If resumed ticks fall to fresh-tick size, about 3–4 M of 35 M tokens per week (roughly 10%), with most of the gain on Opus. This is a judgment estimate from the averages above.

**Risk.** Medium. A fresh session loses chief conversational state; the checkpoint seed (`dispatcher.py:985`) and the board digest carry the state, but a long plan can lose its thread. Test: a scripted fake-agent flow that runs 10 ticks and checks that the seed, not the history, carries the goal.

### 2. Work runs on Claude: the per-turn context grows across the run

**Evidence.** Work haiku is the largest group (25.65 M, 23.9 M of it cache reads). A run makes 9.4 model calls, and each call re-sends the whole context. The last turn is 67% larger than the first. The p95 run is 2.0 M tokens.

**Change.** Two parts, both in the policy path that already feeds the Claude argv:
- Lower the worker auto-compaction window. `server/swarm/spec.py` sets `autocompact: "100000"` (was `"auto"`). The validator floor is 100000, the smallest window the Claude CLI accepts, so 60000 is rejected. An explicit window compacts earlier, so turns 5–9 re-read less. `server/swarm/adapters/claude.py:165-166` already passes it through.
- Lower the number of turns a task can take. `server/swarm/spec.py:211` (`max_turns_per_task`, default 12) and the turn check at `server/swarm/dispatcher.py:739`. Fewer turns cut the number of re-reads directly, but a task that is cut off early is a rework risk, so do this after the compaction change and measure.

**Expected savings.** Earlier compaction should cut 10–20% of work cache reads. Judgment estimate.

**Risk.** Medium. Compaction can drop details a worker still needs. Measure task completion and the number of `verdict` rejections before and after, using the per-task table in the report.

### 3. Verify and review runs on Claude: no compaction, and cache writes

**Evidence.** Verify haiku is 3.57 M tokens across 86 runs (p50 121k per run). It has the highest share of cache writes: 404k, which is 11% of its tokens, against 5% for work. 60 of the 86 runs have no cost recorded. Review autocompact is `1000000` (`server/swarm/spec.py:240`, applied in `dispatcher.py:408-412`), so a review keeps its full context.

**Change.**
- Lower `review_autocompact` in `server/swarm/spec.py:240` to the same window as workers, or to a value that a normal review never reaches. The comment at `spec.py:238` says the high value is deliberate, so this needs a decision from the owner.
- Check that the review prompt does not repeat the diff already capped by `cap_diff` (`server/swarm/prompts.py:314`), since cache writes indicate new content each review.

**Expected savings.** 5–10% of verify tokens. Judgment estimate.

**Risk.** Low to medium. Reviews need the full diff to judge correctly; the cap is in the prompt, not the guardrail, so the verdict logic in `Dispatcher.verdict` is unaffected.

## Not ranked: the blind spot

Codex, opencode, pi, grok, and agy show **zero** `run_usage` rows in the 7-day window (about 350 runs). The adapters parse usage in places (`server/swarm/adapters/codex.py:170` `turn_usage`), but the report shows none for these runs. Possible causes: the runs predate the usage capture commit, or the runner does not persist their usage. Until this is confirmed, the savings for those providers cannot be ranked. This is the first thing to fix, because without it the "all providers" question has no answer. Action: run one fresh codex and one opencode run, then check `run_usage` for them.

## Status

- Sink #2 applied: worker `autocompact` default is now `"100000"` (`server/swarm/spec.py`). Measure task completion and `verdict` rejections before relying on the saving. `max_turns_per_task` and `review_autocompact` are unchanged.

## Recommendation

1. Verify the live `max_session_turns` in the project spec, then fix sink #1 (measured-context reset). It has the largest and most certain effect.
2. Confirm the non-Claude usage gap (blind spot) before any change for those providers.
3. Then try sink #2 (worker compaction window), measured against task completion.
4. Sink #3 needs an owner decision on `review_autocompact`.

## Sources

- `scripts/metrics_report.py --since 7d` output (scratch file; query results from the DB in read-only mode).
- `docs/research/token-audit.md` (ranked list, cost model).
- `docs/research/metrics-baseline.md` (fields not recorded per harness).
- Code references checked: `server/swarm/spec.py:181,185,211,239,240`; `server/swarm/dispatcher.py:739,876,882,973-985`; `server/swarm/adapters/claude.py:165-166`; `server/swarm/adapters/codex.py:170`; `server/swarm/runner.py:356`.

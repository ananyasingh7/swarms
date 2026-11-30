# No-harm gate: token and quality regression bench

Scope: `scripts/regression_bench.py`, its committed baseline `scripts/regression_baseline.json`, and
the CI test `server/tests/test_regression_bench.py`. No UI, UX, or styling changes.

## TL;DR

- A fixed suite of four canned tasks runs through the real dispatcher, Postgres, and the live
  `swarmctl` API. By default every agent is the scripted fake agent, so the run is free and
  deterministic (±1 token across repeated runs).
- Each run's usage lands in `run_usage` exactly as a real harness would write it. The bench reads it
  back per run: input, cached, cache-write and output tokens, turns, wall time, prompt and
  instruction bytes, and the verifier's verdict.
- The gate fails (exit 1) when the success rate drops or total tokens rise more than 10%, in total
  or in any single case.
- The pytest runs the same suite in CI and also pins prompt bytes and the fields task, review and
  handoff prompts must keep.
- **First finding for the token goal:** in the fake suite, chief turns are 66% of all tokens
  (8,821 of 13,368). The workers and verifiers are cheap; every chief wake sends the full board
  digest. Attacking chief tick size is the biggest lever, ahead of worker prompts.

## Suite

| case | what it models | builder | verifier | expected |
|---|---|---|---|---|
| `tiny_bugfix` | fix `add()` and add a test | work | approves | approved |
| `doc_edit` | add a section to `docs/guide.md` | work | approves | approved |
| `review_known_diff` | reviewer must reject a diff that does more than asked | work | rejects | rejected |
| `handoff_after_ratelimit` | builder hits a rate limit and fails over to a second account | rate-limited, fallback | approves | approved |

Each case gets its own throwaway git repo and its own project (`bench-<case>`). The builder task is
created through the dispatcher directly; the chief is an idle fake that only reads its board.

## What is recorded

Per run (from `runs` joined to `run_usage`, plus `verdict` events):

- `kind` (work | chief | verify), `harness`, `model`, `account`, `status`
- `tokens`: `input`, `cached` (cache reads), `cache_write`, `output`, `total`
- `wall_seconds` (ended minus started), `prompt_bytes`, `instruction_bytes`
- `verdict` (approve | reject) for verifier runs

Per case: `expected`, `outcome`, `passed`, `turns` (builder task), `wall_seconds` (first run start to
last run end), `tokens`, and the runs.

Outcome is `approved` when the last verdict approves and the builder task is `done`; `rejected` when
the last verdict rejects; otherwise `unresolved:<status>`.

## Fake mode is not free of real spend

Fake mode must never spawn a real CLI. The dispatcher can fail over to any installed harness, so the
bench keeps every real harness in the registry for planning, but each one runs the fake agent
(`FakeStandIn`). A test asserts that no adapter in fake mode is a real one.

This was a real bug found while building the bench: the first run failed twice and the dispatcher
auto-handed the task to `claude:claude-haiku-5-5`, which spent real tokens. The stand-in fixes it.

## Token numbers in fake mode

`fake_agent.py` now reports `input_tokens` (prompt plus instructions characters, divided by four)
and `output_tokens` (emitted text characters, divided by four) on its `result` event. The fake
adapter turns that into a `RunUsage`, so the numbers flow through the same `run_usage` path as
real harnesses. They are estimates: they track prompt and output size, which is what the gate needs
to catch prompt and handoff bloat. They say nothing about model quality or real token counts.

## Gate

`python scripts/regression_bench.py` compares against `scripts/regression_baseline.json`:

| check | fails when |
|---|---|
| success rate | lower than the baseline |
| total tokens | more than 10% above the baseline |
| per-case tokens | any case more than 10% above its baseline |
| case outcome | any case does not match its expected outcome |
| case presence | a baseline case is missing from the run |

Exit codes: `0` pass, `1` regression, `2` setup error (missing baseline, `--live` without
`--baseline`, bad database name, DB down). Setup errors are refused before any run starts.
Prompt-byte changes are printed as a note by the script, and they fail the pytest, which pins them.

Where the baseline came from: it was recorded on this branch (`swarm/t_cc919a9b`, main plus the
bench commits), not on main. Main does not report fake-agent tokens, so the numbers cannot be
reproduced there; they are reproducible on any branch with these commits.

Current baseline (fake mode, 4/4 passed):

| case | input | cached | output | total | turns |
|---|---|---|---|---|---|
| tiny_bugfix | 3,043 | 0 | 11 | 3,054 | 1 |
| doc_edit | 3,020 | 0 | 11 | 3,031 | 1 |
| review_known_diff | 4,043 | 0 | 15 | 4,058 | 1 |
| handoff_after_ratelimit | 3,214 | 0 | 11 | 3,225 | 1 |
| **total** | 13,320 | 0 | 48 | **13,368** | 4 |

By kind: chief 8,821 · work 2,143 · verify 2,404.

## Usage

`scripts/` has its own `ruff.toml` that extends the server's lint and format rules, and
`scripts/bench_paths.py` puts `server/` on `sys.path` before the `swarm` imports. Lint with either
`ruff check scripts/` from the repo root or `cd server && ruff check ../scripts/`; both use the same rules.

```bash
# throwaway database: the run drops its public schema, so the name must end in _bench or _test
createdb swarm_gate_bench
server/.venv/bin/python scripts/regression_bench.py --dsn postgresql://localhost/swarm_gate_bench
server/.venv/bin/python scripts/regression_bench.py --json --out /tmp/run.json   # full per-run report
server/.venv/bin/python scripts/regression_bench.py --write-baseline              # re-record after an intended change
```

CI: `cd server && SWARM_TEST_DSN=postgresql://localhost/swarm_test pytest tests/test_regression_bench.py`
runs the suite and checks the gate, the prompt digests, and the required fields. The whole server
suite runs the same way.

To update the baseline after an intentional prompt or handoff change, re-record it with
`--write-baseline` and say so in the commit: the numbers moving is the point of the gate, so the
commit should explain why.

## Live mode (`--live`, off by default)

`--live --builder HARNESS:MODEL:PROVIDER --verifier HARNESS:MODEL:PROVIDER [--chief ...]` runs the
same four cases with real harnesses in the same throwaway repos. It spends real tokens. It needs an
explicit `--baseline` (there is no default live baseline): without it the run exits `2` before
spending any tokens, and `--write-baseline` never falls back to the committed fake baseline. Compare
it only with a live baseline recorded the same way. Verifier and builder must be on different providers, or the
verdict will not auto-merge.

Live mode is implemented but was **not run** while building this; the first live baseline still has
to be recorded.

## Limits

- Fake outcomes are scripted. The gate proves the swarm's plumbing (prompts, verdict flow, handoff,
  usage accounting, token growth), not that a model would do the task well.
- Four cases is a smoke gate, not coverage. Add a case when a prompt or handoff path has no test.
- Chief turns are triggered by events, so their number can change with timing. In practice this
  suite has been stable to ±1 token over repeated runs; the 10% tolerance is there for real-harness
  noise.
- Chief prompts include the current time, so their bytes are not pinned; only the chief's role
  instructions are.

## Open items

- `FakeStandIn` means a handoff in fake mode reports the stand-in's harness name while running the
  fake agent. That is deliberate (no real spend) but confusing in event logs; it only happens when a
  fake run fails twice.
- Live baseline: record once with a chosen builder and verifier.
- Chief token reduction is the next target (see TL;DR). This gate is what will prove a change to the
  chief's prompt or wake policy actually saved tokens without losing success.

# Metrics

Generated 2026-11-30T09:46:21+00:00 by `scripts/http_metrics.py` (fake agents, throwaway DB, live API on 127.0.0.1, `Accept-Encoding: gzip`).

## HTTP: wire bytes and latency

| Endpoint | Status | Wire bytes | Median ms | p95 ms | Samples |
|---|---:|---:|---:|---:|---:|
| GET /api/projects | 200 | 476 | 1.82 | 2.95 | 30 |
| GET /api/projects/{id} (board) | 200 | 1,437 | 7.15 | 9.74 | 30 |
| GET /api/events (board history, exclude bulky) | 200 | 982 | 1.55 | 2.07 | 30 |
| GET /api/stream (SSE) | 200 | 26 | 3.11 | 3.66 | 3 |

SSE wire bytes are what arrived during an idle 1s window (the `retry:` preamble plus any events); its latency is time to response headers.

## Per-turn token baselines (regression bench, fake mode)

Cases passed: 4/4, turns: 4.

| Kind | Input | Cached | Cache write | Output | Total |
|---|---:|---:|---:|---:|---:|
| all cases | 11,749 | 0 | 0 | 40 | 11,789 |

| Case | Turns | Passed | Total tokens |
|---|---:|:---:|---:|
| tiny_bugfix | 1 | yes | 2,182 |
| doc_edit | 1 | yes | 2,176 |
| review_known_diff | 1 | yes | 4,097 |
| handoff_after_ratelimit | 1 | yes | 3,334 |

Total tokens by run kind: chief 6,570, verify 2,815, work 2,404

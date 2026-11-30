# ABOUTME: Wire-metrics report: seeds a throwaway DB with the regression bench's canned tasks, then
# ABOUTME: measures bytes and latency for the board, project list, events, and SSE over real HTTP.
"""Usage (from the repo root):
  server/.venv/bin/python scripts/http_metrics.py                  # print the report
  server/.venv/bin/python scripts/http_metrics.py --write METRICS.md
  server/.venv/bin/python scripts/http_metrics.py --samples 50 --json

The database must be throwaway (name ends in _bench or _test): each run drops its public schema.
Token numbers are fake-mode estimates from the regression bench (see regression_bench.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

import bench_paths  # noqa: F401  (puts server/ on sys.path)
import regression_bench as rb

SSE_WINDOW_SECONDS = 1.0


async def _timed_get(client: httpx.AsyncClient, url: str, samples: int) -> dict:
    """Wire bytes are what httpx read off the socket (gzip included); latency is headers + body."""
    times: list[float] = []
    wire = 0
    status = 0
    for _ in range(samples):
        start = time.perf_counter()
        resp = await client.get(url)
        times.append((time.perf_counter() - start) * 1000)
        wire = resp.num_bytes_downloaded
        status = resp.status_code
    return _stats(url, status, wire, times)


async def _timed_sse(client: httpx.AsyncClient, url: str, samples: int) -> dict:
    """Opens the stream, records time to response headers, then counts bytes over an idle window."""
    times: list[float] = []
    wire = 0
    status = 0
    for _ in range(samples):
        start = time.perf_counter()
        async with client.stream("GET", url) as resp:
            status = resp.status_code
            times.append((time.perf_counter() - start) * 1000)
            got = 0
            deadline = time.perf_counter() + SSE_WINDOW_SECONDS
            async for chunk in resp.aiter_raw():
                got += len(chunk)
                if time.perf_counter() >= deadline:
                    break
            wire = got
    return _stats(url, status, wire, times)


def _stats(url: str, status: int, wire: int, times: list[float]) -> dict:
    ordered = sorted(times)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {
        "url": url,
        "status": status,
        "wire_bytes": wire,
        "samples": len(times),
        "median_ms": round(statistics.median(times), 2),
        "p95_ms": round(p95, 2),
    }


async def measure(plane: rb.Plane, samples: int) -> dict:
    base = f"http://127.0.0.1:{plane.port}/api"
    headers = {"Accept-Encoding": "gzip"}
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=30) as client:
        projects = (await client.get("/projects")).json()
        project_id = projects[0]["id"]
        endpoints = [
            ("GET /api/projects", "/projects"),
            ("GET /api/projects/{id} (board)", f"/projects/{project_id}"),
            (
                "GET /api/events (board history, exclude bulky)",
                f"/events?project_id={project_id}&exclude=tool_result,thinking",
            ),
        ]
        rows = []
        for label, path in endpoints:
            row = await _timed_get(client, path, samples)
            row["label"] = label
            rows.append(row)
        sse = await _timed_sse(client, f"/stream?project_id={project_id}", max(3, samples // 10))
        sse["label"] = "GET /api/stream (SSE)"
        rows.append(sse)
    return {"project_id": project_id, "endpoints": rows}


async def run(dsn: str, samples: int) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="swarm-metrics-"))
    try:
        async with rb.open_plane(dsn, tmp, rb.FAKE_HARNESSES) as plane:
            report = await rb.run_suite(plane, rb.FAKE_TARGETS, 120.0)
            http = await measure(plane, samples)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "http": http,
        "tokens": report["summary"],
        "cases": {
            name: {"passed": case["passed"], "turns": case["turns"], "tokens": case["tokens"]}
            for name, case in report["cases"].items()
        },
    }


def render_markdown(result: dict) -> str:
    http = result["http"]
    tokens = result["tokens"]
    lines = [
        "# Metrics",
        "",
        f"Generated {result['generated_at']} by `scripts/http_metrics.py` "
        "(fake agents, throwaway DB, live API on 127.0.0.1, `Accept-Encoding: gzip`).",
        "",
        "## HTTP: wire bytes and latency",
        "",
        "| Endpoint | Status | Wire bytes | Median ms | p95 ms | Samples |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in http["endpoints"]:
        lines.append(
            f"| {row['label']} | {row['status']} | {row['wire_bytes']:,} | "
            f"{row['median_ms']} | {row['p95_ms']} | {row['samples']} |"
        )
    lines += [
        "",
        "SSE wire bytes are what arrived during an idle "
        f"{SSE_WINDOW_SECONDS:.0f}s window (the `retry:` preamble plus any events); "
        "its latency is time to response headers.",
        "",
        "## Per-turn token baselines (regression bench, fake mode)",
        "",
        f"Cases passed: {tokens['passed']}/{tokens['cases']}, turns: {tokens['turns']}.",
        "",
        "| Kind | Input | Cached | Cache write | Output | Total |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    total = tokens["tokens"]
    lines.append(
        f"| all cases | {total['input']:,} | {total['cached']:,} | {total['cache_write']:,} | "
        f"{total['output']:,} | {total['total']:,} |"
    )
    lines += ["", "| Case | Turns | Passed | Total tokens |", "|---|---:|:---:|---:|"]
    for name, case in result["cases"].items():
        lines.append(
            f"| {name} | {case['turns']} | {'yes' if case['passed'] else 'no'} | "
            f"{case['tokens']['total']:,} |"
        )
    by_kind = tokens.get("tokens_by_kind", {})
    if by_kind:
        kinds = ", ".join(f"{kind} {count:,}" for kind, count in sorted(by_kind.items()))
        lines += ["", f"Total tokens by run kind: {kinds}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get("SWARM_BENCH_DSN", rb.DEFAULT_DSN))
    parser.add_argument("--samples", type=int, default=30, help="requests per GET endpoint")
    parser.add_argument("--write", type=Path, help="write the markdown report to this path")
    parser.add_argument("--json", action="store_true", help="print the raw result as JSON")
    args = parser.parse_args(argv)
    if problem := rb._check_dsn(args.dsn):
        print(problem, file=sys.stderr)
        return 2
    result = asyncio.run(run(args.dsn, max(1, args.samples)))
    if args.write:
        args.write.write_text(render_markdown(result))
        print(f"wrote {args.write}")
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    elif not args.write:
        print(render_markdown(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

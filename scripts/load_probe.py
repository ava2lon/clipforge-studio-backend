#!/usr/bin/env python3
"""Controlled HTTP load probe for ClipForge backend health/capabilities.

Usage:
    python scripts/load_probe.py --base http://127.0.0.1:8791 --requests 60 --concurrency 6

Measures read-only endpoints only (/health, /capabilities). Never submits
jobs. Intended for staging/local capacity baselines — do not point it at
production without an explicit decision, and keep request counts modest.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def probe_one(base: str, path: str) -> tuple[float, int]:
    started = time.perf_counter()
    try:
        request = urllib.request.Request(f"{base}{path}", headers={"User-Agent": "clipforge-load-probe"})
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
            status = response.status
    except Exception:
        status = 0
    return (time.perf_counter() - started) * 1000, status


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(pct / 100 * (len(ordered) - 1)))))
    return ordered[index]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--path", default="/health")
    args = parser.parse_args()

    jobs = [(args.base.rstrip("/"), args.path)] * args.requests
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        results = list(pool.map(lambda target: probe_one(*target), jobs))
    latencies = [ms for ms, _ in results]
    failures = sum(1 for _, status in results if status != 200)
    summary = {
        "path": args.path,
        "requests": args.requests,
        "concurrency": args.concurrency,
        "failures": failures,
        "p50_ms": round(percentile(latencies, 50), 2),
        "p95_ms": round(percentile(latencies, 95), 2),
        "max_ms": round(max(latencies), 2) if latencies else 0,
        "mean_ms": round(statistics.mean(latencies), 2) if latencies else 0,
    }
    print(json.dumps(summary, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

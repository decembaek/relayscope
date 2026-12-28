"""Compare routing policies against the same controlled failures with no model keys.

Run with 'npm run dev' in a second terminal. Uses the Python standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import urlparse

POLICIES = ("single", "retry", "failover", "resilient")
# Exactly 20 asks. The mix is intentionally fault-heavy, not a production distribution.
CASES = (
    *("healthy" for _ in range(10)),
    "transient", "transient", "rate-limit", "timeout", "outage",
    "invalid", "cut-before", "denied", "all-down", "cut-after",
)
Row = dict[str, Any]


def percentile(values: list[float], fraction: float) -> float:
    """Nearest rank, including failures in the end-to-end latency distribution."""
    return sorted(values)[math.ceil(fraction * len(values)) - 1]


def is_complete(status: int, raw: bytes, stream: bool) -> bool:
    if status != 200:
        return False
    try:
        if not stream:
            return bool(json.loads(raw)["choices"][0]["message"]["content"].strip())
        parts = [line[6:] for line in raw.decode().splitlines() if line.startswith("data: ")]
        if not parts or parts[-1] != "[DONE]":
            return False
        events = [json.loads(value) for value in parts[:-1]]
        if any("error" in event for event in events):
            return False
        choices = [c for event in events for c in event["choices"]]
        return bool(choices and choices[-1]["finish_reason"] in ("stop", "length")
                    and any(c["delta"].get("content") for c in choices))
    except (ValueError, IndexError, KeyError, AttributeError, TypeError):
        return False


def summarize(rows: list[Row]) -> Row:
    latencies = [r["wall_ms"] for r in rows]
    complete = sum(r["complete"] for r in rows)
    return {
        "requests": len(rows),
        "complete": complete,
        "completion_pct": round(100 * complete / len(rows), 2),
        "upstream_calls": sum(r["attempts"] for r in rows),
        "backup_calls": sum(r["slot"]=="backup" for r in rows),
        "calls_per_request": round(statistics.mean(r["attempts"] for r in rows), 3),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "recovered_by_backup": sum(r["slot"] == "backup" and r["complete"] for r in rows),
        "incomplete_http_200": sum(r["http"] == 200 and not r["complete"] for r in rows),
    }


def local_base(url: str) -> str:
    parsed = urlparse(url)
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost")
            or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError("Use the loopback lab server only")
    return url.rstrip("/")


def validate_lab(url: str) -> None:
    with request.urlopen(local_base(url) + "/healthz", timeout=5) as response:
        if json.load(response) != {"name": "relayscope", "mode": "lab"}:
            raise ValueError("Refusing to inject failures into a non-lab endpoint")


def measure(base: str, run: str, policy: str, case: str, number: int) -> Row:
    stream = case.startswith("cut-")
    payload = {"model": "chat", "messages": [{"role": "user", "content": "health check"}],
               "stream": stream, "max_tokens": 30}
    headers = {"Content-Type": "application/json", "Authorization": "Bearer demo",
               "x-relay-policy": policy, "x-relay-run": run, "x-relay-scenario": case}
    req = request.Request(base + "/v1/chat/completions", json.dumps(payload).encode(), headers)
    start = time.perf_counter_ns()
    try:
        response = request.urlopen(req, timeout=10)
    except error.HTTPError as exc:
        response = exc
    with response:
        raw = response.read(65536)
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        if not response.headers.get("x-relay-trace"):
            raise RuntimeError(f"Invalid lab response, HTTP {response.status}. Check the Worker logs.")
        row = {"policy": policy, "case": case, "sample": number, "http": response.status,
               "complete": is_complete(response.status, raw, stream), "wall_ms": round(elapsed, 2),
               "attempts": int(response.headers["x-relay-attempts"]),
               "slot": response.headers["x-relay-slot"], "path": response.headers["x-relay-path"],
               "revision": response.headers["x-relay-version"]}
    return row


def guard(rows: list[Row]) -> None:
    for r in rows:
        expected = (r["case"] == "healthy"
                    or (r["case"] == "transient" and r["policy"] != "single")
                    or (r["policy"] in ("resilient", "failover") and r["case"] not in ("denied", "cut-after", "all-down")))
        if expected != r["complete"] or not 1 <= r["attempts"] <= 3:
            raise RuntimeError(f"Policy regression {r}")
        if r["case"] in ("denied", "cut-after") and r["attempts"] != 1:
            raise RuntimeError(f"Unsafe replay {r}")


def evaluate(base: str, rounds: int, concurrency: int, seed: int) -> Row:
    base = local_base(base)
    validate_lab(base)
    prefix = uuid.uuid4().hex[:12]
    jobs = [(policy, case, i) for i, case in enumerate(CASES * rounds) for policy in POLICIES]
    random.Random(seed).shuffle(jobs)

    def isolated(job: tuple[str, str, int]) -> Row:
        policy, case, i = job
        # Fresh ledger per sample. Revision also namespaces policies.
        return measure(base, f"{prefix}-{i}", policy, case, i)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        rows = list(pool.map(isolated, jobs))
    guard(rows)
    summary = {policy: summarize([r for r in rows if r["policy"] == policy]) for policy in POLICIES}
    # A separate timeline explicitly shares state. The cost of retries is visible here.
    burst = [measure(base, prefix+"-burst", "resilient", "outage", i) for i in range(8)]
    if ([r["attempts"] for r in burst] != [3, 3, 1, 1, 1, 1, 1, 1]
            or not all(r["complete"] for r in burst)):
        raise RuntimeError("Circuit did not protect the primary in the outage burst")
    return {
        "source": "loopback Worker and SQLite, simulated model transports",
        "seed": seed, "rounds": rounds, "concurrency": concurrency,
        "per_policy": dict(Counter(CASES * rounds)),
        "latency": "wall clock through response EOF, failures included, nearest rank",
        "summary": summary, "shared_circuit_burst": burst,
        "samples": sorted(rows, key=lambda r: (r["policy"], r["sample"])),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8787")
    parser.add_argument("--rounds", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--concurrency", type=int, choices=range(1, 17), default=4)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=Path("local-reports/eval.json"))
    args = parser.parse_args()
    result = evaluate(args.base, args.rounds, args.concurrency, args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["summary"], indent=2))
    print("Burst calls", [r["attempts"] for r in result["shared_circuit_burst"]])
    print("Report", args.out)

"""Replay ten scenarios through four gateways and a real HTTP test provider."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import time
from collections import Counter
from contextlib import AsyncExitStack
from pathlib import Path

import aiohttp
from aiohttp import web

from relayscope.config import Model, Policy, Settings
from relayscope.server import create_app, serve_local
from tools.evaluate_models import stream_text, write

POLICIES = ("single", "retry", "failover", "resilient")
CASES = (
    ("healthy",) * 10
    + ("transient",) * 2
    + (
        "outage",
        "timeout",
        "rate-limit",
        "denied",
        "invalid",
        "cut-before",
        "cut-after",
        "all-down",
    )
)
OUTAGE_STEPS = [3, 3, 1, 1, 1, 1, 1, 1]


def provider():
    """Only this loopback provider interprets the synthetic text. No fault API in production."""
    seen = Counter()

    async def handle(request):
        payload = await request.json()
        key = payload["messages"][0]["content"]
        case = key.split("|")[0]
        primary = payload["model"] == "primary"
        await asyncio.sleep(0.05 if primary else 0.08)
        if case == "all-down":
            return web.Response(status=503)
        if primary:
            seen[key] += 1
            if case == "outage" or (case == "transient" and seen[key] == 1):
                return web.Response(status=503)
            if case == "denied":
                return web.Response(status=401)
            if case == "timeout":
                await asyncio.sleep(2)
            if case == "rate-limit":
                return web.Response(status=429, headers={"Retry-After": "8"})
            if case == "invalid":
                return web.json_response({"choices": []})
        if payload["stream"]:

            def event(delta, finish=None):
                return (
                    "data: "
                    + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})
                    + "\n\n"
                )

            body = event({"role": "assistant"})
            if not primary or case != "cut-before":
                body += event({"content": "text"})
            if not primary:
                body += event({}, "stop") + "data: [DONE]\n\n"
            return web.Response(text=body, content_type="text/event-stream")
        return web.json_response(
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handle)
    return app


def gateway(base, policy, shared=False):
    models = [Model(name="primary", url=base)]
    if policy in ("failover", "resilient"):
        models.append(Model(name="standby", url=base))
    settings = Settings(
        models=models,
        revision="bench-" + policy,
        policy=Policy(
            retries=int(policy in ("retry", "resilient")),
            timeout_ms=250,
            deadline_ms=1500,
            circuit_failures=2 if shared else 0,
        ),
    )
    return create_app(settings)


async def measure(client, base, case, policy, index):
    stream = case.startswith("cut-")
    payload = {
        "model": "chat",
        "stream": stream,
        "messages": [{"role": "user", "content": f"{case}|{policy}|{index}"}],
    }
    started = time.perf_counter()
    async with client.post(base + "/v1/chat/completions", json=payload) as response:
        raw = await response.text()
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        ok = False
        if response.status == 200:
            if stream:
                try:
                    ok = bool(stream_text(raw))
                except ValueError:
                    pass
            else:
                ok = bool(json.loads(raw)["choices"][0]["message"]["content"].strip())
        return {
            "case": case,
            "policy": policy,
            "sample": index,
            "http": response.status,
            "complete": ok,
            "wall_ms": elapsed,
            "attempts": int(response.headers["X-Relay-Attempts"]),
            "model": response.headers["X-Relay-Model"],
            "path": response.headers["X-Relay-Path"],
        }


def percentile(values, percentage):
    return sorted(values)[math.ceil(len(values) * percentage / 100) - 1]


def summarize(rows):
    latency = [r["wall_ms"] for r in rows]
    return {
        "requests": len(rows),
        "complete": sum(r["complete"] for r in rows),
        "upstream_calls": sum(r["attempts"] for r in rows),
        "backup_calls": sum(r["model"] == "standby" for r in rows),
        "p50_ms": percentile(latency, 50),
        "p95_ms": percentile(latency, 95),
        "incomplete_http_200": sum(r["http"] == 200 and not r["complete"] for r in rows),
    }


def verify(report):
    samples = report["samples"]
    expected = CASES * report["rounds"]
    if len(samples) != len(expected) * len(POLICIES):
        raise ValueError("Wrong number of samples")
    for name in POLICIES:
        rows = sorted([r for r in samples if r["policy"] == name], key=lambda r: r["sample"])
        if [(r["sample"], r["case"]) for r in rows] != list(enumerate(expected)):
            raise ValueError(f"Unpaired samples for {name}")
        if report["summary"][name] != summarize(rows):
            raise ValueError(f"Stale summary for {name}")
        for r in rows:
            case = r["case"]
            completed = (
                case == "healthy"
                or (case == "transient" and name != "single")
                or (
                    name in ("resilient", "failover")
                    and case not in ("all-down", "cut-after", "denied")
                )
            )
            if completed != r["complete"] or not 1 <= r["attempts"] <= 3:
                raise ValueError(f"Policy regression {r}")
            if case in ("denied", "cut-after") and r["attempts"] != 1:
                raise ValueError(f"Unsafe replay {r}")
    burst = report["burst"]
    if [r["attempts"] for r in burst] != OUTAGE_STEPS or not all(r["complete"] for r in burst):
        raise ValueError("Circuit regression")


async def evaluate(rounds: int, concurrency: int, seed: int):
    async with AsyncExitStack() as stack:
        base = await stack.enter_async_context(serve_local(provider()))
        endpoints = {
            name: await stack.enter_async_context(serve_local(gateway(base, name)))
            for name in POLICIES
        }
        client = await stack.enter_async_context(
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        )
        jobs = [(name, case, i) for i, case in enumerate(CASES * rounds) for name in POLICIES]
        random.Random(seed).shuffle(jobs)
        limit = asyncio.Semaphore(concurrency)

        async def run(name, case, i):
            async with limit:
                return await measure(client, endpoints[name], case, name, i)

        samples = await asyncio.gather(*(run(*job) for job in jobs))
        rows = sorted(samples, key=lambda r: (r["policy"], r["sample"]))
        burst_url = await stack.enter_async_context(serve_local(gateway(base, "resilient", True)))
        burst = [await measure(client, burst_url, "outage", "resilient", i) for i in range(8)]
    report = {
        "source": "Standalone gateways with loopback HTTP fixtures. Circuits enabled only for burst.",
        "seed": seed,
        "rounds": rounds,
        "concurrency": concurrency,
        "latency": "End-to-end through EOF including failed responses; nearest rank.",
        "summary": {p: summarize([r for r in rows if r["policy"] == p]) for p in POLICIES},
        "burst": burst,
        "samples": rows,
    }
    verify(report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, choices=range(1, 21), default=5)
    parser.add_argument("--concurrency", type=int, choices=range(1, 17), default=4)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=Path("local-reports/run.json"))
    args = parser.parse_args()
    result = asyncio.run(evaluate(args.rounds, args.concurrency, args.seed))
    write(args.out, result)
    print(json.dumps(result["summary"], indent=2))
    print("Burst", [r["attempts"] for r in result["burst"]])

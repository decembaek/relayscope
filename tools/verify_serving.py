"""Start an isolated gateway and real local models, stop one child and verify recovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import re
import signal
import subprocess
import time
from pathlib import Path

import aiohttp

from relayscope import __version__
from relayscope.artifacts import find_runtime
from relayscope.config import LocalModel, load_config
from relayscope.server import GATEWAY, create_app, serve_local


async def wait_for(changed, condition, seconds=120):
    async with asyncio.timeout(seconds):
        while not condition():
            changed.clear()
            await changed.wait()


async def request(client, route, *, stream=False):
    start = time.monotonic()
    data = {
        "model": route,
        "stream": stream,
        "max_tokens": 16,
        "temperature": 0,
        "messages": [{"role": "user", "content": "Reply with only the digit for 2+2."}],
    }
    async with client.post("/v1/chat/completions", json=data) as result:
        if result.status != 200:
            raise RuntimeError(f"{route} failed: HTTP {result.status}")
        if stream:
            wire = await result.text()
            assert wire.endswith("data: [DONE]\n\n")
            events = [
                json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: {")
            ]
            answer = "".join(
                e["choices"][0]["delta"].get("content", "") for e in events if e.get("choices")
            )
        else:
            body = await result.json()
            assert body["model"] == route
            answer = body["choices"][0]["message"]["content"]
        assert answer.strip()
        return {
            "route": route,
            "stream": stream,
            "model": result.headers["X-Relay-Model"],
            "replica": int(result.headers["X-Relay-Replica"]),
            "path": result.headers["X-Relay-Path"],
            "output_chars": len(answer.strip()),
            "latency_ms": round(1000 * (time.monotonic() - start), 2),
        }


def environment() -> dict:
    version = subprocess.run(
        [str(find_runtime()), "--version"], timeout=15, capture_output=True, text=True, check=True
    )
    build = re.search(r"build (\d+)", version.stdout + version.stderr)
    return {
        "gateway": __version__,
        "system": platform.system(),
        "arch": platform.machine(),
        "llama_cpp_build": build.group(1) if build else None,
    }


def assert_reaped(pids):
    for pid in pids:
        assert pid
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        raise RuntimeError("Managed child survived gateway shutdown")


async def replica_experiment(settings):
    model = settings.local_models()[0]
    settings.models = [model]
    model.replicas = 2
    model.devices = None
    model.gpu_layers = 0
    app = create_app(settings)
    pool = app[GATEWAY].manager.pools[model.name]
    async with serve_local(app) as url, aiohttp.ClientSession(base_url=url) as client:
        await wait_for(pool.changed, lambda: pool.ready == 2)
        rows = list(await asyncio.gather(request(client, model.name), request(client, model.name)))
        assert {row["replica"] for row in rows} == {0, 1}
        first, survivor = pool.workers
        victim, healthy = first.pid, survivor.pid
        assert victim and healthy and victim != healthy and pool.ready == 2
        os.kill(victim, signal.SIGKILL)
        await wait_for(pool.changed, lambda: first.phase == "backoff", seconds=10)
        rows.append(await request(client, model.name, stream=True))
        assert rows[-1]["replica"] == 1 and rows[-1]["path"] == "call"
        await wait_for(pool.changed, lambda: pool.ready == 2)
        assert first.pid != victim and survivor.pid == healthy
        assert first.restarts == 1 and survivor.restarts == 0
        rows.append(await request(client, model.name))
        assert rows[-1]["replica"] == 0
        pids = [w.pid for w in pool.workers]
    assert_reaped(pids)
    return {
        "config": "local.yaml",
        "model": model.name,
        "sha256": model.sha256,
        "replicas": 2,
        "gpu_layers": 0,
        "events": ["concurrent", "concurrent", "replica_0_killed", "replica_0_rejoined"],
        "requests": rows,
        "restarts": [w.restarts for w in pool.workers],
        "children_reaped": True,
    }


async def experiment(*, cpu: bool = False, device: str | None = None, two_replicas=False) -> dict:
    settings = load_config("local.yaml")
    if (
        settings.services
        or len(settings.models) != 2
        or not all(
            isinstance(m, LocalModel) and m.replicas == 1 and m.auto_start and m.route == "chat"
            for m in settings.models
        )
    ):
        raise ValueError("Expected the two local.yaml managed models only")
    if two_replicas:
        return await replica_experiment(settings)
    models = settings.local_models()
    for m in models:
        if cpu:
            m.gpu_layers = 0
            m.devices = None
        if device:
            m.gpu_layers = "all"
            m.devices = [device]
    main, backup = [model.name for model in models]
    app = create_app(settings)
    manager = app[GATEWAY].manager
    primary = manager.pools[main].workers[0]
    rows = []
    async with serve_local(app) as url, aiohttp.ClientSession(base_url=url) as client:
        for pool in manager.pools.values():
            await wait_for(pool.changed, lambda pool=pool: pool.ready)
        async with client.get("/v1/models") as r:
            routes = [d["id"] for d in (await r.json())["data"]]
        assert set(routes) == {"chat", main, backup}
        rows.append(await request(client, main))
        rows.append(await request(client, backup, stream=True))
        rows.append(await request(client, "chat"))
        # Only touch the child started by this in-process manager, never a PID from a remote API.
        first_pid = primary.pid
        assert first_pid and primary.phase == "ready"
        start = time.monotonic()
        os.kill(first_pid, signal.SIGKILL)
        await wait_for(primary.changed, lambda: primary.phase == "backoff", seconds=10)
        rows.append(await request(client, "chat", stream=True))
        assert rows[-1]["path"] == "call,fallback"
        await wait_for(
            primary.changed, lambda: primary.phase == "ready" and primary.pid != first_pid
        )
        recovery_ms = round(1000 * (primary.ready_at - start), 2)
        rows.append(await request(client, "chat"))
        assert primary.restarts >= 1
        assert [row["model"] for row in rows] == [main, backup, main, backup, main]
        pids = [w.pid for p in manager.pools.values() for w in p.workers]
    assert_reaped(pids)
    return {
        "config": "local.yaml",
        "models": [
            {"name": m.name, "sha256": m.sha256, "gpu_layers": m.gpu_layers, "devices": m.devices}
            for m in models
        ],
        "events": ["direct", "direct_stream", "primary", "primary_killed", "primary_rejoined"],
        "requests": rows,
        "primary_restarts": primary.restarts,
        "kill_to_ready_ms": recovery_ms,
        "children_reaped": True,
    }


def main():
    if not __debug__:
        raise RuntimeError("Verification requires Python assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cpu", action="store_true")
    mode.add_argument("--device", help="use all layers on e.g. MTL0")
    mode.add_argument("--two-replicas", action="store_true", help="test two CPU replicas")
    args = parser.parse_args()
    info = environment()
    report = asyncio.run(experiment(**vars(args)))
    report["environment"] = info
    key = "cpu" if args.cpu else "device" if args.device else "auto"
    if args.two_replicas:
        key = "replicas"
    path = Path("local-reports") / f"managed-{key}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    recovery = f"{report['kill_to_ready_ms']} ms" if "kill_to_ready_ms" in report else "1 replica"
    print(
        f"{key}: {len(report['requests'])} completions, recovery: {recovery}, children stopped. See {path}"
    )


if __name__ == "__main__":
    main()

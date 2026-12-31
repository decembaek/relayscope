"""Process-boundary tests. The fake server is an isolated POSIX child, no downloaded weights."""

import asyncio
import json
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
import yaml
from aiohttp import web

from relayscope.config import parse_config
from relayscope.server import GATEWAY, create_app, serve_local
from tools.verify_serving import wait_for

from .helpers import CHAT, REQUEST, ok

pytestmark = pytest.mark.skipif(os.name != "posix", reason="local serving requires Unix sockets")
ADMIN = {"Authorization": "Bearer admin-dedicated-123"}
TEAM = {"Authorization": "Bearer team-dedicated-456"}


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    server = tmp_path / "llama-server"
    code = Path(__file__).with_name("fake_llama.py").read_text()
    server.write_text(code.replace("#!/usr/bin/env python3", f"#!{sys.executable}"))
    server.chmod(0o700)
    monkeypatch.setenv("RELAY_LLAMA_SERVER", str(server))
    monkeypatch.setenv("RELAY_ADMIN_KEY", ADMIN["Authorization"].split()[1])
    monkeypatch.setenv("TEAM_KEY", TEAM["Authorization"].split()[1])
    monkeypatch.setenv("SHOULD_NOT_LEAK", "test-only-secret")
    monkeypatch.setenv("LLAMA_ARG_HOST", "should-not-leak")

    def define(name, **kwargs):
        path = tmp_path / f"{name}.gguf"
        path.write_bytes(b"GGUF" + bytes(96))
        return {"name": name, "runtime": "llama-cpp", "model_path": str(path), **kwargs}

    return define


@asynccontextmanager
async def gateway(*models, admin=True, serving=None, **kwargs):
    spec = {
        "health_interval_ms": 80,
        "health_timeout_ms": 250,
        "failure_threshold": 2,
        "shutdown_timeout_s": 1,
        "restart_backoff_ms": 200,
        "max_backoff_ms": 500,
        "startup_timeout_s": 5,
        **(serving or {}),
    }
    if admin:
        spec["admin_key_env"] = "RELAY_ADMIN_KEY"
    settings = parse_config(yaml.safe_dump({"models": list(models), "serving": spec, **kwargs}))
    app = create_app(settings)
    async with (
        serve_local(app) as base,
        aiohttp.ClientSession(base_url=base, timeout=aiohttp.ClientTimeout(total=10)) as client,
    ):
        yield client, app[GATEWAY].manager


async def ready(pool):
    await wait_for(pool.changed, lambda: pool.ready == len(pool.workers), seconds=8)


async def send(c, name="chat", **fields):
    response = await c.post(CHAT, json={**REQUEST, "model": name, **fields})
    await response.read()
    return response


async def test_auto_start_direct_names_and_routing(setup):
    async with gateway(
        setup("alpha", replicas=2, devices=["CUDA0", "CUDA1"], gpu_layers=32),
        setup("beta", gpu_layers=0),
    ) as (c, manager):
        await asyncio.gather(*(ready(p) for p in manager.pools.values()))
        primary = manager.pools["alpha"]
        pids = [w.pid for p in manager.pools.values() for w in p.workers]
        assert len(set(pids)) == 3
        assert (await c.get("/readyz")).status == 200
        models = (await (await c.get("/v1/models")).json())["data"]
        assert [m["id"] for m in models] == ["chat", "alpha", "beta"]
        for i, name in enumerate(["chat", "alpha", "alpha", "chat"]):
            result = await send(c, name)
            assert result.status == 200
            assert result.headers["X-Relay-Replica"] == str(i % 2)
            assert f"alpha:CUDA{i % 2}:32" in await result.text()
            assert (await result.json())["model"] == name
        assert "beta:none:0" in await (await send(c, "beta")).text()
        history = await (await c.get("/v1/traces")).json()
        assert history["traces"][0]["steps"][0]["replica"] == 0
        assert (await send(c, "not-registered")).status == 404
        status = await (await c.get("/v1/serving")).text()
        assert "pid" not in status and "gguf" not in status
        assert "should-not-leak" not in status
        metrics = await (await c.get("/metrics")).text()
        assert 'relayscope_replica_calls_total{model="alpha",replica="0"} 2' in metrics
        assert primary.workers[0].in_flight == 0
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


async def test_auth_and_maintenance_stop_do_not_leak_or_autostart(setup):
    service = {"id": "one", "key_env": "TEAM_KEY", "routes": ["alpha"]}
    async with gateway(setup("alpha"), setup("beta"), services=[service]) as (c, m):
        await ready(m.pools["alpha"])
        assert (await c.get("/admin/models")).status == 401
        assert (await c.get("/admin/models", headers=TEAM)).status == 401
        assert (await c.get("/v1/serving", headers=ADMIN)).status == 401
        assert (await c.post("/admin/models/alpha/stop", headers=TEAM)).status == 401
        assert (await c.post("/admin/models/alpha/not-an-action", headers=ADMIN)).status == 404
        assert (await c.post("/admin/models/nope/start", headers=ADMIN)).status == 404
        assert not m.pools["alpha"].disabled
        assert "beta" not in await (await c.get("/v1/serving", headers=TEAM)).text()
        assert "beta" not in await (await c.get("/metrics", headers=TEAM)).text()
        assert (await c.post(CHAT, json=REQUEST, headers=TEAM)).status == 404
        original = m.pools["alpha"].workers[0].pid
        async with c.get("/admin/models", headers=ADMIN) as result:
            assert (await result.json())["models"][0]["replicas"][0]["pid"] == original
        assert (await c.post("/admin/models/alpha/stop", headers=ADMIN)).status == 200
        assert m.pools["alpha"].workers[0].pid is None
        response = await c.post(CHAT, json={**REQUEST, "model": "alpha"}, headers=TEAM)
        assert response.status == 503 and "model_stopped" in await response.text()
        for action in ["start", "restart"]:
            assert (await c.post(f"/admin/models/alpha/{action}", headers=ADMIN)).status == 202
            await ready(m.pools["alpha"])
            pid = m.pools["alpha"].workers[0].pid
            assert pid and pid != original
            original = pid
    async with gateway(setup("alpha"), admin=False) as (c, _):
        assert (await c.post("/admin/models/alpha/stop", headers=ADMIN)).status == 404


async def test_service_counters_do_not_include_other_users(setup, monkeypatch):
    monkeypatch.setenv("OTHER_KEY", "other-test-service-456")
    other = {"Authorization": "Bearer other-test-service-456"}
    services = [{"id": "first", "key_env": "TEAM_KEY"}, {"id": "second", "key_env": "OTHER_KEY"}]
    async with gateway(setup("shared"), services=services) as (c, m):
        await ready(m.pools["shared"])
        async with c.post(CHAT, json=REQUEST, headers=TEAM) as r:
            assert r.status == 200
        for headers, count in ((TEAM, 1), (other, 0)):
            async with c.get("/metrics", headers=headers) as r:
                assert (
                    'relayscope_replica_calls_total{model="shared",replica="0"} ' + str(count)
                    in await r.text()
                )
            async with c.get("/v1/serving", headers=headers) as r:
                assert (await r.json())["models"][0]["replicas"][0]["calls"] == count


async def test_replaced_weights_are_rejected_before_lazy_load(setup):
    item = setup("unloaded", auto_start=False)
    async with gateway(item, setup("backup")) as (c, m):
        await ready(m.pools["backup"])
        await asyncio.to_thread(Path(item["model_path"]).write_bytes, b"GGUF" + bytes(200))
        r = await send(c)
        assert r.status == 200 and r.headers["X-Relay-Model"] == "backup"
        worker = m.pools["unloaded"].workers[0]
        assert worker.last_error == "model_changed" and worker.pid is None


async def test_client_disconnect_releases_replica_and_service_count(setup, tmp_path):
    hold = tmp_path / "a.flag"
    hold.write_text("hold")
    async with gateway(setup("a")) as (c, m):
        pool = m.pools["a"]
        async with c.post(CHAT, json={**REQUEST, "stream": True}) as r:
            assert b"active" in await r.content.readline()
            assert pool.busy
            r.close()
        await wait_for(pool.changed, lambda: not pool.busy, 3)
        hold.unlink()
        assert not pool.workers[0].in_flight
        assert (await send(c)).status == 200


async def test_loopback_cli_start_stop_and_status(setup):
    async with gateway(setup("alpha", auto_start=False)) as (c, manager):
        async with c.get("/healthz") as response:
            port = str(response.url.port)

        async def cli(*args):
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "relayscope",
                "--port",
                port,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=12)
            assert proc.returncode == 0, err.decode()
            return json.loads(out)

        assert (await cli("--status"))["models"][0]["desired"] == 0
        assert (await cli("--start", "alpha"))["desired"] == 1
        await ready(manager.pools["alpha"])
        assert (await cli("--status"))["models"][0]["ready"] == 1
        assert (await cli("--stop", "alpha"))["desired"] == 0


async def test_stopped_primary_skips_cache_and_falls_back_to_existing_url(setup):
    provider = web.Application()

    async def backup(req):
        assert (await req.json())["model"] == "hosted"
        assert "Authorization" not in req.headers
        return ok("existing")

    provider.router.add_post(CHAT, backup)
    async with (
        serve_local(provider) as url,
        gateway(setup("primary"), {"name": "hosted", "url": url}, policy={"cache_ttl_s": 60}) as (
            c,
            _,
        ),
    ):
        assert (await send(c, temperature=0)).headers["X-Relay-Model"] == "primary"
        await c.post("/admin/models/primary/stop", headers=ADMIN)
        resp = await send(c, temperature=0)
        assert resp.headers["X-Relay-Model"] == "hosted"
        assert "existing" in await resp.text()


async def test_crash_replaces_only_dead_replica(setup):
    async with gateway(setup("pair", replicas=2)) as (c, m):
        pool = m.pools["pair"]
        await ready(pool)
        a, b = pool.workers
        old = a.pid
        sibling = b.pid
        os.kill(old, signal.SIGKILL)
        await wait_for(pool.changed, lambda: a.phase == "backoff", 3)
        assert (await send(c)).headers["X-Relay-Replica"] == "1"
        await ready(pool)
        assert a.pid != old and a.restarts == 1 and b.pid == sibling and b.restarts == 0


async def test_health_failure_restart_and_recovery(setup, tmp_path):
    async with gateway(setup("health"), setup("backup")) as (c, m):
        pool = m.pools["health"]
        await ready(pool)
        await ready(m.pools["backup"])
        first = pool.workers[0].pid
        flag = tmp_path / "health.flag"
        flag.write_text("unhealthy")
        await wait_for(pool.changed, lambda: pool.workers[0].phase == "backoff", 4)
        assert pool.workers[0].last_error == "health_failed"
        flag.unlink()
        resp = await send(c)
        assert resp.headers["X-Relay-Model"] == "backup"
        assert resp.headers["X-Relay-Path"] == "call,fallback"
        await ready(pool)
        assert pool.workers[0].pid != first
        assert (await send(c)).headers["X-Relay-Model"] == "health"


@pytest.mark.parametrize(
    "name,error",
    [("exit", "load_failed"), ("mismatch", "startup_timeout"), ("sleep", "startup_timeout")],
)
async def test_bad_startup_does_not_claim_ready(setup, name, error):
    async with gateway(setup(name), serving={"startup_timeout_s": 1}) as (c, m):
        pool = m.pools[name]
        await wait_for(pool.changed, lambda: pool.workers[0].phase == "backoff", 5)
        assert pool.workers[0].last_error == error
        assert (await c.get("/healthz")).status == 200
        assert (await c.get("/readyz")).status == 503
        assert (await send(c)).status == 503


async def test_busy_lease_is_not_evicted_and_overflow_falls_back(setup, tmp_path):
    hold = tmp_path / "a.flag"
    hold.write_text("hold")
    async with gateway(
        setup("a", auto_start=False, memory_mib=50),
        setup("b", auto_start=False, memory_mib=50),
        serving={"memory_budget_mib": 50},
    ) as (c, m):
        assert m.reserved == 0
        async with c.post(CHAT, json={**REQUEST, "model": "a", "stream": True}) as r:
            assert b"active" in await r.content.readline()
            assert m.reserved == 50
            assert (await send(c, "a")).status == 503
            b = await send(c, "b")
            assert b.status == 503 and "memory_budget" in await b.text()
            assert m.pools["a"].ready == 1
            hold.unlink()
            assert "[DONE]" in await r.text()
        assert (await send(c, "b")).status == 200
        assert not m.pools["a"].running
        assert m.reserved == 50


async def test_stop_drains_sse_and_accepts_no_new_leases(setup, tmp_path):
    hold = tmp_path / "a.flag"
    hold.write_text("hold")
    async with gateway(setup("a"), setup("b")) as (c, m):
        await ready(m.pools["b"])
        async with c.post(CHAT, json={**REQUEST, "model": "a", "stream": True}) as r:
            assert b"active" in await r.content.readline()
            assert (await send(c)).headers["X-Relay-Model"] == "b"
            async with c.post("/admin/models/a/stop", headers=ADMIN) as stop:
                # A stuck stream is forcibly closed at the configured drain deadline.
                assert stop.status == 200
            assert m.pools["a"].disabled
            assert "stream_interrupted" in await r.text()
            assert (await send(c)).headers["X-Relay-Model"] == "b"


async def test_lazy_coalesces_first_load_and_idles_out(setup):
    async with gateway(setup("a", parallel=4, auto_start=False, idle_timeout_s=1)) as (c, m):
        pool = m.pools["a"]
        assert not pool.running
        replies = await asyncio.gather(*(send(c) for _ in range(4)))
        assert all(r.status == 200 for r in replies)
        assert len({(await r.json())["choices"][0]["message"]["content"] for r in replies}) == 1
        old = pool.workers[0].pid
        await wait_for(pool.changed, lambda: not pool.running, 4)
        assert pool.workers[0].phase == "cold"
        assert (await send(c)).status == 200
        assert pool.workers[0].pid != old


async def test_local_text_only_and_child_crashes_during_post(setup):
    async with gateway(setup("a"), policy={"retries": 0}) as (c, m):
        blocked = await send(
            c,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://example.com/not-fetched"},
                        }
                    ],
                }
            ],
        )
        assert blocked.status == 400
        await ready(m.pools["a"])
        old = m.pools["a"].workers[0].pid
        resp = await send(c, messages=[{"role": "user", "content": "exit_now"}])
        assert resp.status == 503
        await wait_for(m.pools["a"].changed, lambda: m.pools["a"].workers[0].pid != old, 3)
        await ready(m.pools["a"])
        assert (await send(c)).status == 200

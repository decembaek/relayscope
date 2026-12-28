import asyncio
import json
from email.utils import formatdate
from unittest.mock import patch

import pytest
from aiohttp import web

from relayscope.config import Settings
from relayscope.protocol import retry_after
from relayscope.state import Cache, Circuit, State, Trace

from .helpers import environment, ok

KEY_A = "a" * 32
KEY_B = "b" * 32
A = {"Authorization": "Bearer " + KEY_A}
B = {"Authorization": "Bearer " + KEY_B}


@pytest.fixture
def subjects(monkeypatch):
    monkeypatch.setenv("TEST_A", KEY_A)
    monkeypatch.setenv("TEST_B", KEY_B)
    return [{"id": "catalog", "key_env": "TEST_A"}, {"id": "support", "key_env": "TEST_B"}]


async def test_authentication_route_allowlist_and_history_scope(subjects):
    subjects[0]["routes"] = ["chat"]
    subjects[1]["routes"] = ["summarize"]

    async def handler(request, body):
        return ok()

    models = [{"name": "a", "url": "{base}"}, {"name": "b", "url": "{base}", "route": "summarize"}]
    async with environment(handler, models=models, services=subjects) as env:
        for path in ("/v1/models", "/v1/traces", "/metrics"):
            assert (await env.client.get(path)).status == 401
        assert (await env.send()).status == 401
        assert (await env.send(headers=A, model="summarize")).status == 404
        assert (await env.send(headers=B, model="chat")).status == 404
        assert (await env.send(headers=A)).status == 200
        assert len((await env.history(A))["traces"]) == 1
        assert not (await env.history(B))["traces"]
        async with env.client.get("/v1/models", headers=B) as r:
            assert [m["id"] for m in (await r.json())["data"]] == ["summarize"]
        assert (await env.send(headers=B, model="summarize")).headers["X-Relay-Model"] == "b"
        assert all("Authorization" not in headers for _, headers, _ in env.calls)


async def test_independent_quota_and_circuits(subjects):
    subjects[0]["rpm"] = 2

    async def handler(request, body):
        return web.Response(status=503) if body["model"] == "main" else ok()

    async with environment(handler, services=subjects, policy={"circuit_failures": 1}) as env:
        with patch("relayscope.server.time.time", return_value=600):
            assert (await env.send(headers=A)).headers["X-Relay-Path"] == "call,retry,fallback"
            assert (await env.send(headers=A)).headers["X-Relay-Path"] == "skip,fallback"
            r = await env.send(headers=A)
            assert r.status == 429 and r.headers["X-Relay-Attempts"] == "0"
            assert (await env.send(headers=B)).headers["X-Relay-Path"] == "call,retry,fallback"


async def test_cache_is_opt_in_scoped_and_never_replays_backup(subjects):
    calls = 0

    async def handler(req, body):
        nonlocal calls
        calls += 1
        if calls == 1:
            return web.Response(status=503)
        return ok(str(calls))

    async with environment(
        handler, policy={"retries": 0, "cache_ttl_s": 60}, services=subjects
    ) as env:
        assert (await env.send(headers=A, temperature=0)).headers["X-Relay-Model"] == "standby"
        miss = await env.send(headers=A, temperature=0)
        assert miss.headers["X-Relay-Cache"] == "miss"
        hit = await env.send(headers=A, temperature=0)
        assert hit.headers["X-Relay-Cache"] == "hit" and hit.headers["X-Relay-Attempts"] == "0"
        assert hit.headers["X-Relay-Model"] == "main"
        assert (await miss.json())["id"] != (await hit.json())["id"]
        assert (await env.send(headers=B, temperature=0)).headers["X-Relay-Cache"] == "miss"
        assert (await env.send(headers=A, temperature=1)).headers["X-Relay-Cache"] == "bypass"
        assert (
            await env.send(headers={**A, "Cache-Control": "private, no-store"}, temperature=0)
        ).headers["X-Relay-Cache"] == "bypass"
        assert len(env.calls) == 6
        assert (await env.history(A))["stats"]["input_tokens"] == 24


async def test_price_estimates_and_metrics_do_not_include_payloads(caplog):
    async def handler(req, body):
        return ok("sensitive-answer")

    models = [
        {"name": "a", "url": "{base}", "input_usd_per_million": 1.0, "output_usd_per_million": 2.0}
    ]
    with caplog.at_level("INFO", logger="relayscope"):
        async with environment(handler, models=models, log_requests=True) as env:
            assert (await env.send()).status == 200
            stats = (await env.history())["stats"]
            assert stats["input_tokens"] == 6 and stats["output_tokens"] == 3
            assert stats["estimated_usd"] == pytest.approx(0.000012)
            assert stats["unpriced_calls"] == 0
            async with env.client.get("/metrics") as r:
                metrics = await r.text()
            assert 'relayscope_requests_total{service="local"} 1' in metrics
            assert "sensitive-answer" not in metrics + json.dumps(stats) + caplog.text
            assert "do-not-log" not in caplog.text


async def test_concurrent_requests_are_bounded():
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(req, body):
        started.set()
        await release.wait()
        return ok()

    async with environment(handler, policy={"max_in_flight": 1}) as env:
        first = asyncio.create_task(env.send())
        await asyncio.wait_for(started.wait(), 1)
        blocked = await env.send()
        release.set()
        assert blocked.status == 503 and blocked.headers["X-Relay-Attempts"] == "0"
        assert (await first).status == 200
        assert (await env.send()).status == 200


async def test_a_half_open_probe_is_exclusive_across_32_requests():
    probing = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def handler(req, body):
        nonlocal count
        if body["model"] == "main":
            count += 1
            if count == 1:
                return web.Response(status=503)
            if count == 2:
                probing.set()
                await release.wait()
        return ok()

    async with environment(
        handler, policy={"retries": 0, "cooldown_ms": 30, "circuit_failures": 1}
    ) as env:
        assert (await env.send()).headers["X-Relay-Path"] == "call,fallback"
        await asyncio.sleep(0.06)
        owner = asyncio.create_task(env.send())
        await asyncio.wait_for(probing.wait(), 1)
        others = await asyncio.gather(*(env.send() for _ in range(31)))
        release.set()
        assert all(r.headers["X-Relay-Path"] == "skip,fallback" for r in others)
        assert (await owner).headers["X-Relay-Path"] == "probe"
        assert (await env.send()).headers["X-Relay-Path"] == "call"
        assert count == 3


def test_late_success_and_expired_lease_cannot_overwrite_newer_state():
    c = Circuit()
    t = c.acquire(1, 2)
    late = c.acquire(1, 2)
    c.settle(t, "failure", 1, 1, 10)
    c.settle(late, "success", 2, 1, 10)
    assert c.acquire(3, 4) is None
    stale = c.acquire(11, 15)
    current = c.acquire(17, 20)
    assert current.probe
    c.settle(stale, "success", 18, 1, 10)
    assert c.acquire(19, 20) is None
    c.settle(current, "success", 19, 1, 10)
    assert not c.acquire(20, 21).probe


def test_cache_honors_lru_expiry_and_size():
    c = Cache(2, 6)
    c.put(b"a", b"abc", 4)
    c.put(b"b", b"x", 2)
    assert c.get(b"a", 1)
    c.put(b"c", b"xyz", 5)
    assert not c.get(b"b", 1)
    assert not c.get(b"a", 4)
    assert c.size == 3
    c.put(b"c", b"y", 5)
    assert c.size == 1


def test_fixed_window_and_history_bounds():
    state = State(Settings.model_validate({"models": [{"name": "m", "url": "http://localhost"}]}))
    assert state.consume("x", 1, 59)
    assert not state.consume("x", 1, 59.5)
    assert state.consume("x", 1, 60)
    assert not state.consume("x", 1, 58)
    for i in range(120):
        state.record(Trace("x", "chat", str(i), False))
    rows = state.history("x")["traces"]
    assert len(rows) == 100 and rows[-1]["revision"] == "20"


def test_retry_after_dates_and_invalid_values():
    with patch("relayscope.protocol.time.time", return_value=1000):
        assert retry_after(formatdate(1020, usegmt=True)) == 20
        assert retry_after(formatdate(999, usegmt=True)) == 0
        assert retry_after("invalid") == 0 and retry_after("86401") == 86400

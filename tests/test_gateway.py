import asyncio
import io
import json
import time

import pytest
from aiohttp import web

from .helpers import CHAT, REQUEST, environment, ok


async def test_real_http_fallback_with_three_models_and_secret_isolation(monkeypatch):
    monkeypatch.setenv("FIRST_KEY", "provider-A")
    monkeypatch.setenv("SECOND_KEY", "provider-B")

    async def handler(request, body):
        if body["model"] != "c":
            return web.Response(
                status=503, text="do-not-log-response", headers={"Set-Cookie": "foo=private"}
            )
        return ok("success")

    models = [
        {"name": "a", "url": "{base}/v1", "api_key_env": "FIRST_KEY"},
        {"name": "b", "url": "{base}/prefix/v1", "api_key_env": "SECOND_KEY"},
        {"name": "c", "url": "{base}/v1/chat/completions"},
    ]
    async with environment(handler, models=models) as env:
        r = await env.send(
            headers={
                "Authorization": "Bearer user-token",
                "Cookie": "ignore=x",
                "X-Relay-Policy": "single",
            },
            temperature=0.1,
        )
        assert r.status == 200
        assert r.headers["X-Relay-Path"] == "call,retry,fallback,fallback"
        assert r.headers["X-Relay-Model"] == "c"
        assert r.headers["X-Relay-Attempts"] == "4"
        assert (await r.json())["model"] == "chat"
        assert "unrelated" not in await r.text()
        assert [item[0]["model"] for item in env.calls] == ["a", "a", "b", "c"]
        assert env.calls[2][2] == "/prefix/v1/chat/completions"
        assert [item[1].get("Authorization") for item in env.calls] == [
            "Bearer provider-A",
            "Bearer provider-A",
            "Bearer provider-B",
            None,
        ]
        assert all("Cookie" not in h and "X-Relay-Policy" not in h for _, h, _ in env.calls)
        trace = await env.history()
        assert trace["traces"][0]["outcome"] == "recovered"
        assert trace["traces"][0]["id"] == r.headers["X-Relay-Trace"]
        for value in ("user-token", "provider-A", "do-not-log", "success", "http://"):
            assert value not in json.dumps(trace)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422, 302, 307])
async def test_terminal_failures_never_replay(status):
    async def handler(req, body):
        return web.Response(
            status=status, text="sensitive debug text", headers={"Location": "/private"}
        )

    async with environment(handler) as env:
        r = await env.send()
        assert r.status in (400, 502)
        assert len(env.calls) == 1 and "sensitive" not in await r.text()


async def test_transient_recovery():
    count = 0

    async def handler(req, body):
        nonlocal count
        count += 1
        return web.Response(status=503) if count == 1 else ok()

    async with environment(handler) as env:
        assert (await env.send()).headers["X-Relay-Path"] == "call,retry"
        assert (await env.history())["stats"]["retried"] == 1


async def test_all_fail_then_short_circuit():
    async def handler(req, body):
        return web.Response(status=503)

    async with environment(handler) as env:
        for _ in range(2):
            r = await env.send()
            assert r.status == 503 and r.headers["X-Relay-Attempts"] == "3"
        r = await env.send()
        assert r.status == 503 and "Retry-After" in r.headers
        assert r.headers["X-Relay-Path"] == "skip,skip"
        assert len(env.calls) == 6


async def test_retry_after_respected_across_calls():
    async def handler(req, body):
        if body["model"] == "main":
            return web.Response(status=429, headers={"Retry-After": "8"})
        return ok()

    async with environment(handler) as env:
        assert (await env.send()).headers["X-Relay-Path"] == "call,fallback"
        assert (await env.send()).headers["X-Relay-Path"] == "skip,fallback"
        assert len(env.calls) == 3


@pytest.mark.parametrize(
    "failure", ["invalid", "empty", "timeout", "504", "disconnect", "bad_utf8"]
)
async def test_recover_before_output(failure):
    async def handler(req, body):
        if body["model"] != "main":
            return ok()
        if failure == "timeout":
            await asyncio.sleep(1)
        if failure == "504":
            return web.Response(status=504)
        if failure == "empty":
            return ok(" ")
        if failure == "disconnect":
            req.transport.close()
        return web.Response(body=b"\x80" if failure == "bad_utf8" else b"{}")

    async with environment(handler, policy={"timeout_ms": 100, "deadline_ms": 600}) as env:
        r = await env.send()
        assert r.status == 200 and r.headers["X-Relay-Model"] == "standby"
        assert len(env.calls) == (3 if failure == "disconnect" else 2)


@pytest.mark.parametrize("failure", ["refusal", "content_filter", "inband"])
async def test_no_fallback_on_refusal(failure):
    async def handler(req, body):
        if failure == "refusal":
            return web.json_response(
                {"choices": [{"message": {"refusal": "no"}, "finish_reason": "stop"}]}
            )
        if failure == "inband":
            return web.json_response({"error": {"message": "blocked"}})
        return ok("ignored", "content_filter")

    async with environment(handler) as env:
        assert (await env.send()).status == 502
        assert len(env.calls) == 1


async def test_full_deadline_and_timeout_reserve():
    async def handler(req, body):
        await asyncio.sleep(1)
        return ok()

    async with environment(handler, policy={"deadline_ms": 200, "timeout_ms": 1000}) as env:
        start = time.monotonic()
        r = await env.send()
        assert len(env.calls) == 2 and r.status == 504
        assert time.monotonic() - start < 0.8
        assert (await r.json())["error"]["code"] == "deadline"


async def test_labels_fallback_reject_truncation_and_streaming():
    async def handler(req, body):
        return ok("BUY", "length") if body["model"] == "main" else ok(" SELL\n")

    async with environment(handler, labels={"chat": ["BUY", "SELL"]}) as env:
        for _ in range(3):
            r = await env.send()
            assert r.headers["X-Relay-Path"] == "call,fallback"
            assert (await r.json())["choices"][0]["message"]["content"] == "SELL"
        assert (await env.send(stream=True)).status == 400
        assert len(env.calls) == 6
        assert (await env.history())["circuits"][0]["failures"] == 0


async def test_validation_happens_before_provider_calls():
    async def handler(req, body):
        return ok()

    async with environment(handler) as env:
        assert (await env.client.get("/healthz")).status == 200
        assert (await env.client.get("/")).status == 404
        assert (await env.client.post(CHAT, data="not json")).status == 415
        for payload in (
            None,
            [],
            {"messages": []},
            {**REQUEST, "url": "https://other.invalid"},
            {**REQUEST, "n": 2},
            {**REQUEST, "stream": "false"},
            {**REQUEST, "max_tokens": 0},
        ):
            async with env.client.post(
                CHAT, data=json.dumps(payload), headers={"Content-Type": "application/json"}
            ) as r:
                assert r.status == 400
        assert (await env.send(model="not-enabled")).status == 404
        async with env.client.post(
            CHAT,
            data=io.BytesIO(b"x" * (1024 * 1024 + 1)),
            headers={"Content-Type": "application/json"},
        ) as response:
            assert response.status == 413
        assert env.calls == []


async def test_tool_output_passes_through_without_execution():
    call = {"id": "tk", "type": "function", "function": {"name": "search", "arguments": "{}"}}

    async def handler(req, body):
        return web.json_response(
            {
                "choices": [
                    {
                        "message": {"content": None, "tool_calls": [call]},
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        )

    async with environment(handler) as env:
        r = await env.send(tools=[{"type": "function", "function": {"name": "search"}}])
        assert (await r.json())["choices"][0]["message"]["tool_calls"] == [call]
        assert len(env.calls) == 1

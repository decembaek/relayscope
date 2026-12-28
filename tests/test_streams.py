import asyncio
import json

import pytest
from aiohttp import web
from openai import AsyncOpenAI

from .helpers import CHAT, REQUEST, environment, event, ok, stream


@pytest.mark.parametrize(
    "first",
    [
        ": keepalive\n\n",
        event(),
        "data: [DONE]\n\n",
        "data: junk\n\n",
        event() + event(finish="stop"),
    ],
)
async def test_before_visible_content_can_fall_back(first):
    async def handler(req, body):
        if body["model"] == "main":
            return web.Response(text=first, content_type="text/event-stream")
        return stream("replacement")

    async with environment(handler) as env:
        response = await env.send(stream=True)
        assert response.headers["X-Relay-Path"] == "call,fallback"
        text = await response.text()
        assert "replacement" in text and text.endswith("data: [DONE]\n\n")
        assert (await env.history())["traces"][0]["outcome"] == "recovered"


@pytest.mark.parametrize("tail", ["", "data: {bad}\n\n", "data: [DONE]\n\n", event(finish="stop")])
async def test_no_replay_after_visible_delta(tail):
    async def handler(req, body):
        return web.Response(text=event("visible") + tail, content_type="text/event-stream")

    async with environment(handler) as env:
        r = await env.send(stream=True)
        assert r.status == 200 and r.headers["X-Relay-Attempts"] == "1"
        text = await r.text()
        assert "visible" in text and "stream_interrupted" in text and "[DONE]" not in text
        row = (await env.history())["traces"][0]
        assert row["outcome"] == "interrupted" and row["first_delta_ms"] is not None


async def test_tool_deltas_commit_the_stream():
    tool_call = {
        "index": 0,
        "id": "task",
        "type": "function",
        "function": {"name": "search", "arguments": "{"},
    }

    async def handler(req, body):
        return web.Response(
            text=event(delta={"tool_calls": [tool_call]}), content_type="text/event-stream"
        )

    async with environment(handler) as env:
        r = await env.send(
            stream=True, tools=[{"type": "function", "function": {"name": "search"}}]
        )
        assert "stream_interrupted" in await r.text() and len(env.calls) == 1


async def test_deadline_after_first_text_is_reported_in_band():
    async def handler(req, body):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(req)
        await response.write(event("hello").encode())
        await asyncio.sleep(2)
        return response

    async with environment(handler, policy={"deadline_ms": 250}) as env:
        r = await env.send(stream=True)
        text = await r.text()
        assert "hello" in text and "deadline" in text and "[DONE]" not in text
        assert len(env.calls) == 1


async def test_deadline_covers_connected_but_stalled_json_body():
    async def handler(req, body):
        if body["model"] != "main":
            return ok("second")
        res = web.StreamResponse()
        await res.prepare(req)
        await res.write(b'{"choices":')
        await asyncio.sleep(3)
        return res

    async with environment(handler, policy={"timeout_ms": 120}) as env:
        r = await env.send()
        assert r.headers["X-Relay-Path"] == "call,fallback"
        assert "second" in await r.text()


async def test_client_disconnect_stops_work_without_fallback():
    closed = asyncio.Event()

    async def handler(req, body):
        res = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await res.prepare(req)
        await res.write(event("token").encode())
        try:
            await asyncio.sleep(10)
        finally:
            closed.set()
        return res

    async with environment(handler) as env:
        async with env.client.post(CHAT, json={**REQUEST, "stream": True}) as res:
            assert b"token" in await res.content.readline()
        await asyncio.wait_for(closed.wait(), timeout=2)
        assert len(env.calls) == 1
        assert (await env.history())["traces"][0]["outcome"] == "cancelled"


async def test_openai_python_sdk_json_and_fragmented_utf8_stream():
    async def handler(req, body):
        if not body.get("stream"):
            return ok("일반 응답")
        result = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await result.prepare(req)
        raw = (
            event()
            + event("한글")
            + event(finish="stop")
            + 'data: {"choices": [],\r\ndata: "usage":{"prompt_tokens":6,"completion_tokens":1}}\r\n\r\n'
            "data: [DONE]\r\n\r\n"
        ).encode()
        for part in [raw[: raw.index("한".encode()) + 1], raw[raw.index("한".encode()) + 1 :]]:
            await result.write(part)
            await asyncio.sleep(0.01)
        return result

    async with (
        environment(handler) as env,
        AsyncOpenAI(api_key="not-forwarded", base_url=env.base + "/v1", max_retries=0) as sdk,
    ):
        r = await sdk.chat.completions.create(**REQUEST)
        assert r.choices[0].message.content == "일반 응답"
        chunks = await sdk.chat.completions.create(
            **REQUEST, stream=True, stream_options={"include_usage": True}
        )
        events = [c async for c in chunks]
        assert events[0].choices[0].delta.content == "한글"
        assert events[-1].usage.total_tokens == 7
        assert "not-forwarded" not in json.dumps(env.calls, ensure_ascii=False)

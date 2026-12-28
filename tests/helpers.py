import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import yaml
from aiohttp import web

from relayscope.config import parse_config
from relayscope.server import create_app, serve_local

REQUEST = {"model": "chat", "messages": [{"role": "user", "content": "do-not-log-user-text"}]}
CHAT = "/v1/chat/completions"


def ok(text="hello", finish="stop"):
    return web.json_response(
        {
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": finish,
                }
            ],
            "usage": {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9},
            "private": "unrelated provider data",
        }
    )


def event(content=None, finish=None, delta=None):
    if delta is None:
        delta = {"content": content} if content else {"role": "assistant"}
    return (
        "data: "
        + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]}, ensure_ascii=False)
        + "\r\n\r\n"
    )


def stream(text="안녕하세요"):
    wire = ": comment\n\n" + event() + event(text) + event(finish="stop") + "data: [DONE]\n\n"
    return web.Response(text=wire, content_type="text/event-stream")


@asynccontextmanager
async def environment(handler, *, models=None, policy=None, **extra):
    calls = []

    async def dispatch(request):
        body = await request.json()
        calls.append((body, dict(request.headers), request.path))
        return await handler(request, body)

    provider = web.Application()
    provider.router.add_post("/{path:.*}", dispatch)
    async with serve_local(provider) as url:
        targets = models or [
            {"name": "main", "url": "{base}"},
            {"name": "standby", "url": "{base}/v1/"},
        ]
        rows = [{**t, "url": t["url"].replace("{base}", url)} for t in targets]
        config = parse_config(
            yaml.safe_dump({"models": rows, "policy": {"backoff_ms": 0, **(policy or {})}, **extra})
        )
        async with (
            serve_local(create_app(config)) as base,
            aiohttp.ClientSession(base_url=base, timeout=aiohttp.ClientTimeout(total=6)) as client,
        ):

            async def send(headers=None, **kwargs):
                resp = await client.post(CHAT, json={**REQUEST, **kwargs}, headers=headers)
                await resp.read()
                return resp

            async def history(headers=None):
                async with client.get("/v1/traces", headers=headers) as r:
                    assert r.status == 200
                    return await r.json()

            yield SimpleNamespace(base=base, calls=calls, send=send, history=history, client=client)

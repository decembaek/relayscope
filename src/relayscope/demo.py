"""One-command, credential-free HTTP smoke test. No test headers in the gateway."""

import json

import aiohttp
from aiohttp import web

from .config import parse_config
from .server import create_app, serve_local


async def run_demo() -> None:
    calls = []

    async def upstream(request):
        model = (await request.json())["model"]
        calls.append(model)
        if model == "primary":
            return web.json_response({"error": "demo outage"}, status=503)
        return web.json_response(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}
                ]
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", upstream)
    async with serve_local(app) as url:
        settings = parse_config(f"""models:
  - name: primary
    url: {url}/v1
  - name: backup
    url: {url}/v1
""")
        async with serve_local(create_app(settings)) as base, aiohttp.ClientSession() as client:
            for n in range(3):
                async with client.post(
                    base + "/v1/chat/completions",
                    json={"model": "chat", "messages": [{"role": "user", "content": "ping"}]},
                ) as response:
                    output = await response.json()
                    if (
                        response.status != 200
                        or output["choices"][0]["message"]["content"] != "pong"
                    ):
                        raise RuntimeError("Local demo failed")
                    print(
                        json.dumps(
                            {
                                "request": n + 1,
                                "path": response.headers["X-Relay-Path"],
                                "model": response.headers["X-Relay-Model"],
                                "answer": "pong",
                            }
                        )
                    )
    if calls != ["primary", "primary", "backup"] * 2 + ["backup"]:
        raise RuntimeError("Unexpected demo route")

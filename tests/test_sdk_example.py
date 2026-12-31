import asyncio
from urllib.parse import urlsplit

import pytest

from tools.sdk_example import main

from .helpers import environment, ok, stream


@pytest.mark.parametrize(("answer", "code"), [("4", 0), ("5", 1)])
async def test_sdk_example_checks_output_and_selects_route(answer, code, capsys):
    async def handler(req, body):
        return stream(answer) if body["stream"] else ok("4")

    targets = [{"name": "selected", "url": "{base}", "route": "numbers"}]
    async with environment(handler, models=targets) as e:
        args = ["--port", str(urlsplit(e.base).port)]
        assert await asyncio.to_thread(main, [*args, "--list"]) == 0
        assert capsys.readouterr().out.strip() == "numbers" and not e.calls
        args.extend(["--model", "numbers", "--prompt", "2+2?", "--expect", "4"])
        assert await asyncio.to_thread(main, args) == code
        assert len(e.calls) == 2
        assert all(body["messages"][0]["content"] == "2+2?" for body, _, _ in e.calls)
        out = capsys.readouterr().out
        assert "JSON numbers -> selected" in out and "SSE numbers -> selected" in out
        assert f"Exact matches: {2 - code}/2" in out

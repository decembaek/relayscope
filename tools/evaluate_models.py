"""Run the bundled synthetic prompts through two real loopback inference servers."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from relayscope.config import Model, Policy, Settings, load_config
from relayscope.server import create_app, serve_local
from tools.market import VARIANTS, dataset, grade, paired

TASKS = [
    ("echo", "Reply with the single word PONG. Do not explain.", "PONG"),
    ("arithmetic", "Return only the integer. What is 3 + 4?", "7"),
    ("category", "Classify a used smartphone. Choose just one: BOOK, PHONE, or CHAIR.", "PHONE"),
    (
        "intent",
        "Classify this message as BUY or SELL. Return just the label. I want to buy your desk.",
        "BUY",
    ),
    ("price", 'Extract the number from "price: 4700 won". Reply only with digits.', "4700"),
    ("korean", '판매 글에서 물건 이름만 한 단어로 답하세요. "책상 팔아요"', "책상"),
]


def write(path: Path, body: dict):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def stream_text(raw: str) -> str:
    lines = [line.removeprefix("data: ") for line in raw.splitlines() if line.startswith("data: ")]
    if not lines or lines[-1] != "[DONE]":
        raise ValueError("Interrupted stream")
    chunks = [json.loads(line) for line in lines[:-1]]
    choices = [c for chunk in chunks for c in chunk["choices"]]
    if not choices or choices[-1]["finish_reason"] not in ("stop", "length"):
        raise ValueError("Missing finish reason")
    return "".join(c["delta"].get("content", "") for c in choices)


async def call(client, base, route, messages, stream=False):
    async with client.post(
        base + "/v1/chat/completions",
        json={
            "model": route,
            "messages": messages,
            "max_tokens": 16,
            "temperature": 0,
            "stream": stream,
        },
    ) as result:
        status = result.status
        tid = result.headers.get("X-Relay-Trace")
        if status == 200:
            answer = (
                stream_text(await result.text())
                if stream
                else (await result.json())["choices"][0]["message"]["content"]
            )
        elif status == 502 and (await result.json())["error"]["code"] == "invalid_label":
            answer = None
        else:
            raise RuntimeError(f"Check model servers. Gateway returned HTTP {status}")
    async with client.get(base + "/v1/traces") as r:
        row = next(t for t in (await r.json())["traces"] if t["id"] == tid)
    return status, answer, row


async def run_models(conf: Path, out: Path):
    models = load_config(conf).models
    if len(models) != 2 or any(
        not isinstance(model, Model)
        or urlsplit(model.url).hostname not in {"localhost", "127.0.0.1", "::1"}
        or model.api_key_env
        for model in models
    ):
        raise ValueError("Use two keyless local servers only")
    small, large = models
    data = dataset()

    async def outage(request):
        return web.json_response({"error": "injected outage"}, status=503)

    bad = web.Application()
    bad.router.add_post("/v1/chat/completions", outage)
    async with (
        serve_local(bad) as failed,
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as client,
    ):

        def target(m: Model, route: str):
            return m.model_copy(update={"route": route})

        down = Model(name="injected-503", url=failed)
        settings = Settings(
            models=[
                target(small, "small"),
                target(down, "forced"),
                target(large, "forced"),
                target(small, "guarded"),
                target(large, "guarded"),
            ],
            revision=data["id"],
            policy=Policy(retries=0, timeout_ms=12000),
            labels={"guarded": data["labels"]},
        )
        observations = []
        async with serve_local(create_app(settings)) as base:
            for case in data["cases"]:
                messages = [
                    {"role": "system", "content": data["instruction"]},
                    {"role": "user", "content": case["text"]},
                ]
                for variant in VARIANTS:
                    status, answer, row = await call(client, base, variant, messages)
                    steps = [
                        {
                            "slot": "backup" if step["index"] else "primary",
                            "action": step["action"],
                            "result": step["result"],
                            "status": step.get("status"),
                        }
                        for step in row["steps"]
                    ]
                    observations.append(
                        {
                            "id": case["id"],
                            "variant": variant,
                            "http": status,
                            "answer": answer,
                            "steps": steps,
                            "elapsed_ms": row["elapsed_ms"],
                        }
                    )
        summary = grade(observations, data)
        write(
            out / "market.json",
            {
                "dataset": data["id"],
                "models": [m.name for m in models],
                "gate": data["gate"],
                "summary": summary,
                "paired_replay": paired(observations, data),
                "observations": observations,
            },
        )
        for k, v in summary.items():
            print(
                k,
                v["valid"],
                "valid",
                v["correct"],
                "correct",
                v["backup_calls"],
                "fallbacks",
                v["gate"],
            )
        print("paired", paired(observations, data))

        for model in models:
            settings = Settings(
                models=[down, target(model, "chat")], policy=Policy(timeout_ms=12000)
            )
            rows = []
            async with serve_local(create_app(settings)) as base:
                for task, prompt, expected in TASKS:
                    for stream in (False, True):
                        _, answer, row = await call(
                            client, base, "chat", [{"role": "user", "content": prompt}], stream
                        )
                        if not answer or row["outcome"] != "recovered":
                            raise RuntimeError("Expected recovery via loopback model")
                        rows.append(
                            {
                                "task": task,
                                "stream": stream,
                                "path": [s["action"] for s in row["steps"]],
                                "expected": expected,
                                "answer": answer,
                                "exact": answer.strip() == expected,
                                "elapsed_ms": row["elapsed_ms"],
                                "first_delta_ms": row["first_delta_ms"],
                            }
                        )
            exact = sum(row["exact"] for row in rows)
            print(model.name, len(rows), "completed", exact, "exact")
            write(
                out / ("probe-small.json" if model == small else "probe-large.json"),
                {
                    "model": model.name,
                    "inputs": len(TASKS),
                    "completed": len(rows),
                    "exact": exact,
                    "outputs": rows,
                },
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("examples/llama-cpp.yaml"))
    parser.add_argument("--out", type=Path, default=Path("local-reports"))
    args = parser.parse_args()
    asyncio.run(run_models(args.config, args.out))

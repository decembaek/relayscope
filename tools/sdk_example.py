"""Select a model and compare ordinary and streaming replies on a local gateway."""

from __future__ import annotations

import argparse
import os
import sys

from openai import OpenAI

PROMPT = "Reply with only the digit for 2+2."


def ask(client: OpenAI, model: str, prompt: str, *, stream: bool) -> str:
    result = client.chat.completions.with_raw_response.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=64,
        stream=stream,
        temperature=0,
    )
    headers = result.headers
    target = headers.get("x-relay-model", model)
    if replica := headers.get("x-relay-replica"):
        target += f"[{replica}]"
    print("SSE" if stream else "JSON", model, "->", target, headers["x-relay-path"])
    if not stream:
        answer = result.parse().choices[0].message.content or ""
        print(answer)
        return answer
    parts = []
    with result.parse() as events:
        for event in events:
            if event.choices:
                token = event.choices[0].delta.content or ""
                parts.append(token)
                print(token, end="", flush=True)
    print()
    return "".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--list", action="store_true", help="list allowed names and exit")
    parser.add_argument("--model", default="chat")
    parser.add_argument("--prompt", default=PROMPT)
    parser.add_argument("--expect", help="require both replies to match this text after trimming")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    with OpenAI(
        api_key=os.environ.get("RELAY_SERVICE_KEY") or os.environ.get("RELAY_KEY", "local"),
        base_url=f"http://127.0.0.1:{args.port}/v1",
        max_retries=0,
        timeout=70,
    ) as client:
        if args.list:
            for model in client.models.list().data:
                print(model.id)
            return 0
        replies = [ask(client, args.model, args.prompt, stream=s) for s in (False, True)]
        if args.expect is not None:
            matches = sum(reply.strip() == args.expect.strip() for reply in replies)
            print(f"Exact matches: {matches}/2")
            if matches < 2:
                return 1
        return 0


if __name__ == "__main__":
    sys.exit(main())

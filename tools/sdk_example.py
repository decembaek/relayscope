"""Start the local gateway before running this example. Only the SDK is optional."""

import os

from openai import OpenAI


def main():
    with OpenAI(
        api_key=os.environ.get("RELAY_KEY", "local"),
        base_url="http://127.0.0.1:8787/v1",
        max_retries=0,
        timeout=35,
    ) as client:
        messages = [{"role": "user", "content": "Reply with just PONG."}]
        result = client.chat.completions.with_raw_response.create(
            model="chat", messages=messages, max_tokens=16, temperature=0
        )
        print(result.headers["x-relay-path"], result.headers["x-relay-model"])
        print(result.parse().choices[0].message.content)
        with client.chat.completions.create(
            model="chat", messages=messages, max_tokens=16, stream=True, temperature=0
        ) as stream:
            for event in stream:
                if event.choices:
                    print(event.choices[0].delta.content or "", end="", flush=True)
        print()


if __name__ == "__main__":
    main()

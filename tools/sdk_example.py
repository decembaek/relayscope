"""Run with the optional openai package and a local lab Worker. No external API key."""
import uuid

from openai import OpenAI

from evaluate import validate_lab


def main() -> None:
    base = "http://127.0.0.1:8787"
    validate_lab(base)
    with OpenAI(base_url=base + "/v1", api_key="demo", max_retries=0, timeout=5) as api:
        messages = [{"role": "user", "content": "hello"}]
        headers = {"x-relay-run": uuid.uuid4().hex, "x-relay-scenario": "outage"}
        result = api.chat.completions.create(model="chat", messages=messages, extra_headers=headers)
        text = result.choices[0].message.content
        print(result.id, text)
        if not text or "Birch" not in text:
            raise RuntimeError("Expected backup after primary errors")
        headers["x-relay-scenario"] = "cut-before"
        with api.chat.completions.create(
            model="chat", messages=messages, stream=True, extra_headers=headers
        ) as stream:
            text = "".join(chunk.choices[0].delta.content or "" for chunk in stream if chunk.choices)
        print(text)
        if "Birch" not in text:
            raise RuntimeError("Expected recovery before the first visible delta")


if __name__ == "__main__":
    main()

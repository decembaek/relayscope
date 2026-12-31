"""The supported subset of the Chat Completions wire protocol."""

from __future__ import annotations

import json
import math
import time
from collections.abc import AsyncIterator
from email.utils import parsedate_to_datetime
from typing import Any

from aiohttp import ClientResponse

from .config import Target
from .state import Record, Trace, capture_usage

MAX_RESPONSE = 8 * 1024 * 1024
MAX_EVENT = 512 * 1024
DONE = b"data: [DONE]\n\n"


class Failure(Exception):
    """Only these locally assigned codes can be returned to a caller."""

    def __init__(
        self,
        code: str,
        status: int = 502,
        *,
        terminal: bool = False,
        retry: bool = False,
        after: float = 0,
        neutral: bool = False,
    ):
        super().__init__(code)
        self.code, self.status = code, status
        self.terminal, self.retry, self.after = terminal, retry, after
        self.neutral = neutral or terminal


def number(value: str) -> float:
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("Non-finite JSON number")
    return n


def loads(data: bytes) -> Any:
    return json.loads(data.decode("utf-8"), parse_constant=number, parse_float=number)


def dumps(data: Any) -> bytes:
    return json.dumps(data, allow_nan=False, separators=(",", ":")).encode()


def payload_error(body: Any) -> str | None:
    allowed = {
        "model",
        "messages",
        "stream",
        "stream_options",
        "temperature",
        "top_p",
        "stop",
        "max_tokens",
        "max_completion_tokens",
        "presence_penalty",
        "frequency_penalty",
        "seed",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "response_format",
        "n",
        "user",
        "logprobs",
        "top_logprobs",
        "reasoning_effort",
    }
    if not isinstance(body, dict) or body.keys() - allowed:
        return "unsupported_request"
    if not isinstance(body.get("model", "chat"), str):
        return "invalid_model"
    if (
        type(body.get("stream", False)) is not bool
        or type(body.get("n", 1)) is not int
        or body.get("n", 1) != 1
    ):
        return "unsupported_mode"
    if "tools" in body and (not isinstance(body["tools"], list) or not body["tools"]):
        return "invalid_tools"
    if "stream_options" in body and (
        not body.get("stream") or not isinstance(body["stream_options"], dict)
    ):
        return "invalid_stream_options"
    if any(
        type(body[k]) is not int or body[k] <= 0
        for k in ("max_tokens", "max_completion_tokens")
        if k in body
    ):
        return "invalid_token_limit"
    if "temperature" in body and (
        type(body["temperature"]) not in (int, float) or not 0 <= body["temperature"] <= 2
    ):
        return "invalid_temperature"
    messages = body.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 1024:
        return "invalid_messages"
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in (
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
        ):
            return "invalid_messages"
        if not isinstance(msg.get("content"), (str, list)) and not (
            msg.get("role") == "assistant" and msg.get("tool_calls")
        ):
            return "invalid_messages"
    return None


def retry_after(raw: str | None) -> float:
    if not raw:
        return 0
    try:
        seconds = (
            float(raw) if raw.isdigit() else parsedate_to_datetime(raw).timestamp() - time.time()
        )
        return min(86400, max(0, seconds))
    except (OverflowError, ValueError, TypeError, OSError):
        return 0


def check_status(response: ClientResponse):
    status = response.status
    if status == 200:
        return
    if status in (408, 504):
        raise Failure("timeout", 504)
    if status == 429 or status >= 500:
        raise Failure(
            "upstream_limit" if status == 429 else "upstream_error",
            429 if status == 429 else 503,
            retry=True,
            after=retry_after(response.headers.get("Retry-After")),
        )
    # Includes redirects and credentials rejected by a provider. Do not send the input elsewhere.
    raise Failure("upstream_rejected", 400 if status in (400, 413, 422) else 502, terminal=True)


def envelope(trace: Trace) -> Record:
    return {"id": "chatcmpl-" + trace.id, "model": trace.route, "created": int(trace.started_at)}


def decoded(data: bytes) -> Record:
    try:
        value = loads(data)
    except (ValueError, RecursionError):
        raise Failure("bad_response") from None
    if not isinstance(value, dict):
        raise Failure("bad_response")
    if value.get("error"):
        # A streaming provider can return a policy rejection in a 200 response.
        raise Failure("provider_error", terminal=True)
    return value


def validate_finish(value: Any) -> None:
    if value == "content_filter":
        raise Failure("content_filter", terminal=True)
    if value not in ("stop", "length", "tool_calls"):
        raise Failure("bad_response")


def one_choice(body: Record) -> Record:
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise Failure("bad_response")
    return choices[0]


def clean_usage(step: Record) -> Record:
    prompt, completion = step["input_tokens"], step["output_tokens"]
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def content_of(message: Any) -> str:
    if not isinstance(message, dict):
        raise Failure("bad_response")
    if message.get("refusal"):
        raise Failure("refusal", terminal=True)
    content = message.get("content")
    if content is None:
        return ""
    if not isinstance(content, str):
        raise Failure("bad_response")
    return content


def valid_tool(call: Any) -> bool:
    if not isinstance(call, dict) or not call.get("id") or call.get("type") != "function":
        return False
    func = call.get("function")
    return (
        isinstance(func, dict)
        and isinstance(func.get("name"), str)
        and isinstance(func.get("arguments"), str)
    )


async def completion(
    response: ClientResponse,
    trace: Trace,
    model: Target,
    step: Record,
    labels: list[str] | None,
    tools: bool,
) -> bytes:
    raw = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        raw.extend(chunk)
        if len(raw) > MAX_RESPONSE:
            raise Failure("response_too_large")
    data = decoded(bytes(raw))
    capture_usage(step, model, data.get("usage"))
    choice = one_choice(data)
    finish = choice.get("finish_reason")
    validate_finish(finish)
    message = choice.get("message")
    text = content_of(message)
    output = {"role": "assistant", "content": text}
    calls = message.get("tool_calls")
    if labels is not None:
        if finish != "stop" or calls or text.strip() not in labels:
            raise Failure("invalid_label", neutral=True)
        output["content"] = text.strip()
    elif finish == "tool_calls" or calls:
        if (
            not tools
            or finish != "tool_calls"
            or not isinstance(calls, list)
            or not calls
            or not all(valid_tool(c) for c in calls)
        ):
            raise Failure("bad_response")
        output.update(content=text or None, tool_calls=calls)
    elif not text.strip():
        raise Failure("bad_response")
    result = {
        **envelope(trace),
        "object": "chat.completion",
        "choices": [{"index": 0, "message": output, "finish_reason": finish}],
    }
    if "input_tokens" in step:
        result["usage"] = clean_usage(step)
    return dumps(result)


async def events(response: ClientResponse) -> AsyncIterator[bytes]:
    # Buffer at most one SSE event. Decode UTF-8 only after joining all its lines.
    pending = bytearray()
    lines = []
    total = size = 0
    async for block in response.content.iter_chunked(16384):
        total += len(block)
        if total > MAX_RESPONSE:
            raise Failure("response_too_large")
        pending.extend(block)
        start = 0
        while (i := pending.find(b"\n", start)) >= 0:
            line = bytes(pending[start:i]).removesuffix(b"\r")
            start = i + 1
            size += len(line)
            if size > MAX_EVENT:
                raise Failure("event_too_large")
            if not line:
                if lines:
                    yield b"\n".join(lines)
                    lines = []
                size = 0
            elif line.startswith(b"data:"):
                lines.append(line[5:].removeprefix(b" "))
        del pending[:start]
        if len(pending) + size > MAX_EVENT:
            raise Failure("event_too_large")
    raise Failure("stream_interrupted")


def sse(body: Record) -> bytes:
    return b"data: " + dumps(body) + b"\n\n"


async def stream_chunks(
    response: ClientResponse, trace: Trace, model: Target, step: Record, tools: bool
) -> AsyncIterator[bytes]:
    base = {**envelope(trace), "object": "chat.completion.chunk"}
    started = False
    has_tools = False
    finish = None
    async for data in events(response):
        if data.strip() == b"[DONE]":
            if not started or not finish or (finish == "tool_calls") != has_tools:
                raise Failure("bad_response")
            yield sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
            if "input_tokens" in step:
                yield sse({**base, "choices": [], "usage": clean_usage(step)})
            yield DONE
            return
        event = decoded(data)
        capture_usage(step, model, event.get("usage"))
        if event.get("choices") == [] and "input_tokens" in step:
            continue
        choice = one_choice(event)
        if finish is not None:
            raise Failure("bad_response")
        finish = choice.get("finish_reason")
        if finish is not None:
            validate_finish(finish)
        delta = choice.get("delta")
        text = content_of(delta)
        calls = delta.get("tool_calls")
        if calls and (
            not tools
            or not isinstance(calls, list)
            or not all(isinstance(c, dict) and type(c.get("index")) is int for c in calls)
        ):
            raise Failure("bad_response")
        if not text and not calls:
            continue
        partial = {} if started else {"role": "assistant"}
        if text:
            partial["content"] = text
        if calls:
            partial["tool_calls"] = calls
            has_tools = True
        started = True
        yield sse({**base, "choices": [{"index": 0, "delta": partial, "finish_reason": None}]})

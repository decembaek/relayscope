"""One routing transaction. Upstream attempts share a single wall-clock deadline."""

from __future__ import annotations

import asyncio
import math
import random
import time
from contextlib import AsyncExitStack, aclosing

import aiohttp
from aiohttp import web

from .config import Backend, LocalModel
from .protocol import (
    Failure,
    check_status,
    completion,
    envelope,
    loads,
    sse,
    stream_chunks,
)
from .runtime import LOCAL_URL
from .serving import ServingManager
from .state import Circuit, Record, State, Trace


def error_body(code: str) -> Record:
    return {"error": {"message": code.replace("_", " "), "type": "relay_error", "code": code}}


def error(status: int, code: str, headers: dict | None = None) -> web.Response:
    return web.json_response(
        error_body(code), status=status, headers={"Cache-Control": "no-store", **(headers or {})}
    )


class Transaction:
    def __init__(
        self,
        state: State,
        session: aiohttp.ClientSession,
        request: web.Request,
        trace: Trace,
        payload: Record,
        manager: ServingManager,
    ):
        self.state, self.policy = state, state.settings.policy
        self.session, self.request, self.payload = session, request, payload
        self.trace = trace
        self.manager = manager
        self.deadline = trace.started + self.policy.deadline_ms / 1000
        self.labels = state.settings.labels.get(trace.route)
        self.stream: web.StreamResponse | None = None
        self.cache_key: bytes | None = None

    def cache_hit(self) -> web.Response | None:
        body = self.payload
        if (
            self.policy.cache_ttl_s
            and not self.trace.stream
            and not body.get("tools")
            and body.get("temperature") == 0
            and not {"no-cache", "no-store"}.intersection(
                item.strip().split("=")[0]
                for item in self.request.headers.get("Cache-Control", "").lower().split(",")
            )
        ):
            self.cache_key = self.state.cache.key(self.trace.service, body)
            cached = self.state.cache.get(self.cache_key, time.monotonic())
            if cached is not None:
                self.trace.cache = "hit"
                self.trace.outcome = "cached"
                result = loads(cached)
                result.update(envelope(self.trace))
                headers = self.trace.headers()
                headers["X-Relay-Model"] = self.state.settings.groups()[self.trace.route][0].name
                return web.json_response(result, headers=headers)
            self.trace.cache = "miss"
        return None

    async def _send(self, model: Backend, step: Record, cutoff: float) -> web.StreamResponse:
        trace = self.trace
        async with asyncio.timeout_at(cutoff) as timer, AsyncExitStack() as stack:
            if isinstance(model, LocalModel):
                worker = await stack.enter_async_context(self.manager.lease(model, trace.service))
                step["replica"] = worker.index
                session = worker.session
                if session is None:
                    raise Failure("model_unavailable", 503, neutral=True)
                url = LOCAL_URL + "/v1/chat/completions"
                headers = {}
            else:
                session, url, headers = self.session, model.url, model.headers()
            # Never forward user headers, accept redirects or share provider cookies.
            async with session.post(
                url,
                json={**self.payload, "model": model.name},
                allow_redirects=False,
                headers=headers,
            ) as response:
                step["status"] = response.status
                check_status(response)
                if not trace.stream:
                    content = await completion(
                        response, trace, model, step, self.labels, bool(self.payload.get("tools"))
                    )
                    if self.cache_key and step["index"] == 0:
                        self.state.cache.put(
                            self.cache_key, content, time.monotonic() + self.policy.cache_ttl_s
                        )
                    return web.Response(
                        body=content, headers=trace.headers(), content_type="application/json"
                    )
                chunks = stream_chunks(
                    response, trace, model, step, bool(self.payload.get("tools"))
                )
                async with aclosing(chunks):
                    first = await anext(chunks)
                    trace.first_delta_ms = trace.elapsed()
                    # An HTTP 200 or role-only event is insufficient to commit to this model.
                    timer.reschedule(self.deadline)
                    self.stream = web.StreamResponse(
                        headers={
                            **trace.headers(),
                            "Content-Type": "text/event-stream; charset=utf-8",
                            "X-Accel-Buffering": "no",
                        }
                    )
                    await self.stream.prepare(self.request)
                    await self.stream.write(first)
                    async for part in chunks:
                        await self.stream.write(part)
                    await self.stream.write_eof()
                    return self.stream

    async def _try(self, model: Backend, step: Record, cutoff: float) -> web.StreamResponse:
        start = time.monotonic()
        try:
            return await self._send(model, step, cutoff)
        except TimeoutError:
            code = "deadline" if time.monotonic() >= self.deadline else "timeout"
            raise Failure(code, 504) from None
        except aiohttp.ClientError:
            raise Failure("network", 503, retry=True) from None
        except (ValueError, StopAsyncIteration, RecursionError):
            raise Failure("bad_response") from None
        except (BrokenPipeError, ConnectionResetError):
            if self.stream is not None:
                raise asyncio.CancelledError from None
            raise Failure("network", 503, retry=True) from None
        finally:
            step["latency_ms"] = round((time.monotonic() - start) * 1000, 2)

    async def _interrupt(self, problem: Failure) -> web.StreamResponse:
        assert self.stream is not None
        code = "deadline" if problem.code == "deadline" else "stream_interrupted"
        self.trace.outcome, self.trace.error = "interrupted", code
        # SSE has already started. Signal failure in-band and never append [DONE].
        try:
            async with asyncio.timeout(0.5):
                await self.stream.write(sse(error_body(code)))
                await self.stream.write_eof()
        except (TimeoutError, ConnectionError, RuntimeError):
            self.stream.force_close()
        return self.stream

    def _backoff(self, problem: Failure, attempt: int, cutoff: float) -> float | None:
        if not problem.retry:
            return None
        base = self.policy.backoff_ms / 1000 * (2**attempt)
        delay = max(problem.after, random.uniform(base * 0.65, base))
        if delay > self.policy.max_backoff_ms / 1000 or time.monotonic() + delay >= cutoff:
            return None
        return delay

    def _failed(self, problem: Failure) -> web.Response:
        self.trace.error = problem.code
        headers = self.trace.headers()
        if problem.after:
            headers["Retry-After"] = str(math.ceil(problem.after))
        return error(problem.status, problem.code, headers)

    async def execute(self, chain: list[Backend]) -> web.StreamResponse:
        primary = chain[0]
        stopped = isinstance(primary, LocalModel) and (
            self.manager.pools[primary.name].disabled or self.manager.pools[primary.name].draining
        )
        hit = None if stopped else self.cache_hit()
        if hit is not None:
            return hit
        trace, policy = self.trace, self.policy
        problem = Failure("circuit_open", 503)
        for i, model in enumerate(chain):
            now = time.monotonic()
            if now >= self.deadline:
                return self._failed(Failure("deadline", 504))
            circuit = self.state.circuits.setdefault((trace.service, trace.route, i), Circuit())
            ticket = circuit.acquire(now, self.deadline)
            if ticket is None:
                delay = max(circuit.next_try, circuit.probe_until) - now
                step = trace.step(model, i, "skip")
                step.update(result="circuit_open", retry_after_ms=math.ceil(delay * 1000))
                if problem.code == "circuit_open":
                    problem = Failure("circuit_open", 503, after=min(delay, problem.after or delay))
                continue

            retries = (
                model.retries if model.retries is not None else (policy.retries if i == 0 else 0)
            )
            if ticket.probe:
                retries = 0
            timeout = (model.timeout_ms or policy.timeout_ms) / 1000
            # Leave up to a third of the remaining budget for the next candidate.
            reserve = (
                min((self.deadline - now) / 3, policy.timeout_ms / 1000)
                if i + 1 < len(chain)
                else 0
            )
            cutoff = self.deadline - reserve
            health = "neutral"
            hold = 0.0
            try:
                for attempt in range(retries + 1):
                    now = time.monotonic()
                    if now >= cutoff:
                        problem = Failure("deadline", 504)
                        health = "failure"
                        break
                    action = (
                        "probe"
                        if ticket.probe
                        else "retry"
                        if attempt
                        else "fallback"
                        if i
                        else "call"
                    )
                    step = trace.step(model, i, action)
                    try:
                        result = await self._try(model, step, min(now + timeout, cutoff))
                    except asyncio.CancelledError:
                        step["result"] = "cancelled"
                        raise
                    except Failure as exc:
                        problem = exc
                        step["result"] = problem.code
                        if problem.after:
                            step["retry_after_ms"] = math.ceil(problem.after * 1000)
                        if self.stream is not None:
                            health = "failure"
                            return await self._interrupt(problem)
                        if problem.terminal:
                            return self._failed(problem)
                        if time.monotonic() >= self.deadline:
                            health = "failure"
                            return self._failed(Failure("deadline", 504))
                        delay = (
                            self._backoff(problem, attempt, cutoff) if attempt < retries else None
                        )
                        if delay is not None:
                            step["backoff_ms"] = round(delay * 1000, 2)
                            await asyncio.sleep(delay)
                            continue
                        # A wrong class label says nothing about endpoint availability.
                        health = "neutral" if problem.neutral else "failure"
                        hold = problem.after
                        break
                    else:
                        step["result"] = "ok"
                        health = "success"
                        trace.outcome = "recovered" if i else "retried" if attempt else "primary"
                        return result
            finally:
                circuit.settle(
                    ticket,
                    health,
                    time.monotonic(),
                    policy.circuit_failures,
                    policy.cooldown_ms / 1000,
                    hold,
                )
        return self._failed(problem)

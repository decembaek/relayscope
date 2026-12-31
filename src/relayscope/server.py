"""HTTP entry point. A fresh application has no provider state or shared credentials."""

from __future__ import annotations

import asyncio
import hmac
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from .config import LocalModel, Settings
from .protocol import Failure, loads, payload_error
from .router import Transaction, error
from .serving import ServingManager
from .state import State, Trace


@dataclass(frozen=True)
class Principal:
    id: str
    routes: list[str]
    rpm: int


class Gateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.state = State(settings)
        self.groups = settings.groups()
        self.manager = ServingManager(settings)
        self.session: aiohttp.ClientSession

    async def session_context(self, app: web.Application) -> AsyncIterator[None]:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None),
            connector=aiohttp.TCPConnector(limit=self.settings.policy.max_in_flight),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
        ) as session:
            self.session = session
            try:
                await self.manager.start()
                yield
            finally:
                await self.manager.close()

    async def ready(self, request: web.Request) -> web.Response:
        ready = self.manager.available and not self.manager.closing
        return web.json_response(
            {"status": "ready" if ready else "unavailable"},
            status=200 if ready else 503,
            headers={"Cache-Control": "no-store"},
        )

    async def admin(self, request: web.Request) -> web.Response:
        key = self.settings.serving.admin_key()
        auth = request.headers.getall("Authorization", [])
        if not key:
            return error(404, "not_found")
        if (
            len(auth) != 1
            or not auth[0].isascii()
            or not hmac.compare_digest(auth[0], "Bearer " + key)
        ):
            return error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
        headers = {"Cache-Control": "no-store"}
        if request.method in {"GET", "HEAD"}:
            return web.json_response(
                {
                    "reserved_mib": self.manager.reserved,
                    "memory_budget_mib": self.settings.serving.memory_budget_mib,
                    "models": [pool.info(admin=True) for pool in self.manager.pools.values()],
                },
                headers=headers,
            )
        pool = self.manager.pools.get(request.match_info["name"])
        action = request.match_info["action"]
        if not pool or action not in {"start", "stop", "restart"}:
            return error(404, "unknown_action_or_model")
        try:
            info = await self.manager.change(pool, action)
        except Failure as exc:
            return error(exc.status, exc.code)
        return web.json_response(info, status=200 if action == "stop" else 202, headers=headers)

    def authenticate(self, request: web.Request) -> Principal | None:
        routes = list(self.groups)
        rpm = self.settings.policy.rpm
        if not self.settings.services:
            return Principal("local", routes, rpm)
        auth = request.headers.getall("Authorization", [])
        if len(auth) != 1:
            return None
        scheme, _, raw = auth[0].partition(" ")
        if scheme.lower() != "bearer" or not raw.isascii():
            return None
        principal = None
        for service in self.settings.services:
            if hmac.compare_digest(service.key(), raw):
                principal = Principal(
                    service.id,
                    service.routes or routes,
                    service.rpm if service.rpm is not None else rpm,
                )
        return principal

    async def dispatch(self, request: web.Request) -> web.StreamResponse:
        who = self.authenticate(request)
        if who is None:
            return error(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
        if request.path == "/v1/models":
            return web.json_response(
                {
                    "object": "list",
                    "data": [
                        {"id": r, "object": "model", "created": 0, "owned_by": "relayscope"}
                        for r in who.routes
                    ],
                },
                headers={"Cache-Control": "no-store"},
            )
        if request.path == "/v1/traces":
            return web.json_response(
                self.state.history(who.id), headers={"Cache-Control": "no-store"}
            )
        if request.path == "/v1/serving":
            return web.json_response(
                {"models": self.manager.status(who.routes, who.id)},
                headers={"Cache-Control": "no-store"},
            )
        if request.path == "/metrics":
            return web.Response(
                text=self.state.metrics(who.id) + self.manager.metrics(who.routes, who.id),
                headers={"Cache-Control": "no-store"},
                content_type="text/plain",
            )
        if request.content_type != "application/json":
            return error(415, "expected_json")
        try:
            async with asyncio.timeout(15):
                body = loads(await request.read())
        except web.HTTPRequestEntityTooLarge:
            return error(413, "body_too_large")
        except TimeoutError:
            return error(408, "input_timeout")
        except (ValueError, RecursionError):
            return error(400, "invalid_json")
        if issue := payload_error(body):
            return error(400, issue)
        route = body.get("model", "chat")
        if route not in who.routes:
            return error(404, "unknown_model")
        if any(isinstance(m, LocalModel) for m in self.groups[route]):
            # Do not allow a local runtime to dereference client-supplied media URLs.
            for msg in body["messages"]:
                parts = msg.get("content")
                if isinstance(parts, list) and any(
                    not isinstance(p, dict)
                    or p.get("type") != "text"
                    or not isinstance(p.get("text"), str)
                    for p in parts
                ):
                    return error(400, "local_models_require_text")
        stream = body.get("stream", False)
        if route in self.settings.labels and (stream or body.get("tools")):
            return error(400, "labels_require_text_json")
        state = self.state
        trace = Trace(who.id, route, self.settings.revision, stream)
        now = time.time()
        if not state.consume(who.id, who.rpm, now):
            trace.outcome = trace.error = "limited"
            state.record(trace)
            return error(
                429,
                "service_rate_limit",
                {**trace.headers(), "Retry-After": str(60 - int(now) % 60)},
            )
        if state.in_flight >= self.settings.policy.max_in_flight:
            trace.outcome = trace.error = "busy"
            state.record(trace)
            return error(503, "gateway_busy", {**trace.headers(), "Retry-After": "1"})
        state.in_flight += 1
        try:
            transaction = Transaction(state, self.session, request, trace, body, self.manager)
            return await transaction.execute(self.groups[route])
        except asyncio.CancelledError:
            trace.outcome = trace.error = "cancelled"
            raise
        finally:
            state.in_flight -= 1
            state.record(trace)


async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "name": "RelayScope Gateway"})


GATEWAY = web.AppKey("gateway", Gateway)


def create_app(settings: Settings) -> web.Application:
    gateway = Gateway(settings)
    app = web.Application(client_max_size=1024 * 1024)
    app[GATEWAY] = gateway
    app.cleanup_ctx.append(gateway.session_context)
    app.router.add_get("/healthz", health)
    app.router.add_get("/readyz", gateway.ready)
    app.router.add_get("/admin/models", gateway.admin)
    app.router.add_post("/admin/models/{name}/{action}", gateway.admin)
    for path in ("/v1/models", "/v1/traces", "/v1/serving", "/metrics"):
        app.router.add_get(path, gateway.dispatch)
    app.router.add_post("/v1/chat/completions", gateway.dispatch)
    return app


@asynccontextmanager
async def serve_local(app: web.Application) -> AsyncIterator[str]:
    """Use an actual ephemeral loopback socket for demos, evaluations and integration tests."""
    runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=1)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()

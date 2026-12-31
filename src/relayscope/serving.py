"""Shared replica selection, admission control and explicit model lifecycle."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from .artifacts import Fingerprint, prepare
from .config import LocalModel, Settings
from .protocol import Failure
from .runtime import Worker

log = logging.getLogger("relayscope.serving")


class Pool:
    def __init__(self, model: LocalModel):
        self.model = model
        self.changed = asyncio.Event()
        self.workers = [Worker(model, i, self.changed) for i in range(model.replicas)]
        self.reservation = (model.memory_mib or 0) * model.replicas
        self.running = False
        self.disabled = False
        self.draining = False
        self.waiters = 0
        self.cursor = 0
        self.last_use = 0.0

    @property
    def busy(self) -> bool:
        return bool(self.waiters or any(w.in_flight for w in self.workers))

    @property
    def ready(self) -> int:
        if self.disabled or self.draining:
            return 0
        return sum(w.phase == "ready" for w in self.workers)

    def info(self, admin: bool = False, service: str | None = None) -> dict:
        return {
            "name": self.model.name,
            "runtime": self.model.runtime,
            "ready": self.ready,
            "desired": len(self.workers) if self.running and not self.draining else 0,
            "draining": self.draining,
            "replicas": [w.info(admin, service) for w in self.workers],
        }

    def start(self, binary: Path, settings: Settings) -> None:
        if self.running:
            return
        self.disabled = False
        self.running = True
        self.last_use = time.monotonic()
        for w in self.workers:
            w.start(binary, settings.path_for(self.model), settings.serving)

    async def stop(self, grace: int, *, disable: bool) -> None:
        self.draining = True
        self.changed.set()
        try:
            async with asyncio.timeout(grace):
                while any(w.in_flight for w in self.workers):
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            log.warning("Drain deadline reached for %s", self.model.name)
        phase = "stopped" if disable else "cold"
        await asyncio.gather(*(w.stop(phase) for w in self.workers))
        self.running = False
        self.disabled = disable
        self.draining = False
        self.changed.set()

    async def acquire(self, service: str) -> Worker:
        """No await between inspecting a healthy slot and claiming it."""
        while self.running and not self.draining:
            candidates = [w for w in self.workers if w.phase == "ready"]
            if candidates:
                n = len(self.workers)
                worker = min(candidates, key=lambda w: (w.in_flight, (w.index - self.cursor) % n))
                if worker.in_flight >= self.model.parallel:
                    raise Failure("model_busy", 503, neutral=True)
                self.cursor = (worker.index + 1) % n
                worker.active[service] += 1
                worker.calls[service] += 1
                return worker
            if not any(w.phase == "starting" for w in self.workers):
                break
            self.changed.clear()
            await self.changed.wait()
        raise Failure("model_unavailable", 503, neutral=True)


class ServingManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.pools = {m.name: Pool(m) for m in settings.local_models()}
        self.policy = settings.serving
        self.binary: Path | None = None
        self.lock = asyncio.Lock()
        self.reaper: asyncio.Task | None = None
        self.closing = False
        self.actions: set[asyncio.Task] = set()

    @property
    def reserved(self) -> int:
        return sum(pool.reservation for pool in self.pools.values() if pool.running)

    @property
    def available(self) -> bool:
        return len(self.pools) < len(self.settings.models) or any(
            pool.ready or (not pool.running and not pool.disabled) for pool in self.pools.values()
        )

    async def start(self) -> None:
        if not self.pools:
            return
        snapshots: dict[str, Fingerprint] = {}
        self.binary = await asyncio.to_thread(prepare, self.settings, snapshots=snapshots)
        assert self.binary
        for pool in self.pools.values():
            for worker in pool.workers:
                worker.verified = snapshots[pool.model.name]
            if pool.model.auto_start:
                pool.start(self.binary, self.settings)
        if any(p.model.idle_timeout_s for p in self.pools.values()):
            self.reaper = asyncio.create_task(self._reap_idle())

    async def _reap_idle(self) -> None:
        while not self.closing:
            await asyncio.sleep(0.5)
            async with self.lock:
                for p in self.pools.values():
                    ttl = p.model.idle_timeout_s
                    if not ttl or not p.running or p.busy or p.ready != len(p.workers):
                        continue
                    last = max(p.last_use, *(w.ready_at for w in p.workers))
                    if time.monotonic() - last >= ttl:
                        await p.stop(self.policy.shutdown_timeout_s, disable=False)

    async def close(self) -> None:
        self.closing = True
        if not self.pools:
            return
        if self.actions:
            await asyncio.gather(*self.actions, return_exceptions=True)
        async with self.lock:
            if self.reaper:
                self.reaper.cancel()
                await asyncio.gather(self.reaper, return_exceptions=True)
            await asyncio.gather(
                *(p.stop(self.policy.shutdown_timeout_s, disable=True) for p in self.pools.values())
            )

    async def _activate(self, pool: Pool, *, manual: bool) -> None:
        if self.closing or (pool.disabled and not manual):
            raise Failure("model_stopped", 503, neutral=True)
        if pool.running:
            return
        budget = self.policy.memory_budget_mib
        if budget and self.reserved + pool.reservation > budget:
            # Never evict in-flight work or eager models to satisfy a cold start.
            candidates = sorted(
                (
                    p
                    for p in self.pools.values()
                    if p.running
                    and not p.model.auto_start
                    and not p.busy
                    and p.ready == len(p.workers)
                ),
                key=lambda p: p.last_use,
            )
            need = self.reserved + pool.reservation - budget
            if sum(p.reservation for p in candidates) < need:
                raise Failure("memory_budget", 503, neutral=True)
            for victim in candidates:
                if victim.busy:
                    continue
                await victim.stop(self.policy.shutdown_timeout_s, disable=False)
                if self.reserved + pool.reservation <= budget:
                    break
            if self.reserved + pool.reservation > budget:
                raise Failure("memory_budget", 503, neutral=True)
        assert self.binary
        pool.start(self.binary, self.settings)

    async def _change(self, pool: Pool, action: str) -> dict:
        async with self.lock:
            if self.closing:
                raise Failure("shutting_down", 503)
            if action in {"stop", "restart"}:
                await pool.stop(self.policy.shutdown_timeout_s, disable=True)
            if action in {"start", "restart", "lazy"}:
                await self._activate(pool, manual=action != "lazy")
            return pool.info()

    async def change(self, pool: Pool, action: str) -> dict:
        # Finish cleanup even if the client disconnects while a replica drains.
        task = asyncio.create_task(self._change(pool, action))
        self.actions.add(task)

        def done(t: asyncio.Task) -> None:
            self.actions.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(done)
        return await asyncio.shield(task)

    @asynccontextmanager
    async def lease(self, model: LocalModel, service: str) -> AsyncIterator[Worker]:
        pool = self.pools[model.name]
        if pool.disabled or pool.draining or self.closing:
            raise Failure("model_stopped", 503, neutral=True)
        pool.waiters += 1
        try:
            if not pool.running:
                await self.change(pool, "lazy")
            worker = await pool.acquire(service)
        finally:
            pool.waiters -= 1
        try:
            yield worker
        finally:
            worker.active[service] -= 1
            pool.last_use = time.monotonic()
            pool.changed.set()

    def status(self, routes: list[str], service: str) -> list[dict]:
        names = {
            m.name
            for route, models in self.settings.groups().items()
            if route in routes
            for m in models
            if isinstance(m, LocalModel)
        }
        return [pool.info(service=service) for name, pool in self.pools.items() if name in names]

    def metrics(self, routes: list[str], service: str) -> str:
        rows = []
        for pool in self.status(routes, service):
            for w in pool["replicas"]:
                labels = f'model="{pool["name"]}",replica="{w["replica"]}"'
                for key, value in (
                    ("ready", int(w["state"] == "ready" and not pool["draining"])),
                    ("active", w["active"]),
                    ("calls_total", w["calls"]),
                    ("restarts_total", w["restarts"]),
                ):
                    rows.append(f"relayscope_replica_{key}{{{labels}}} {value}\n")
        return "".join(rows)

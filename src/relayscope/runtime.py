"""A supervised llama-server process with one private Unix socket per generation."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import signal
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import aiohttp

from .artifacts import Fingerprint, fingerprint
from .config import LocalModel, Serving

log = logging.getLogger("relayscope.runtime")
GUARD = Path(__file__).with_name("_guard.py").resolve()
LOCAL_URL = "http://localhost"
PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "CUDA_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
    "ROCR_VISIBLE_DEVICES",
    "GGML_METAL_PATH_RESOURCES",
    "LD_LIBRARY_PATH",
)


def command(binary: Path, path: Path, sock: Path, model: LocalModel, index: int) -> list[str]:
    args = [
        str(binary),
        "-m",
        str(path),
        "--alias",
        model.name,
        "--host",
        str(sock),
        "--ctx-size",
        str(model.ctx_size),
        "--parallel",
        str(model.parallel),
        "--cache-ram",
        str(model.cache_ram_mib),
        "--gpu-layers",
        str(model.gpu_layers),
        "--fit",
        "on",
        "--fit-target",
        str(model.gpu_reserve_mib),
        "--no-ui",
        "--offline",
        "--log-disable",
    ]
    if model.threads:
        args.extend(("--threads", str(model.threads)))
    if model.gpu_layers == 0:
        args.extend(("--device", "none"))
    elif model.devices:
        args.extend(("--device", model.devices[index]))
    return args


async def terminate(proc: asyncio.subprocess.Process, grace: int) -> None:
    """Tell the guard to drain its child, then reap the guard even if the child hangs."""
    if proc.stdin:
        proc.stdin.close()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace + 1)
    except TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


class Worker:
    def __init__(self, model: LocalModel, index: int, changed: asyncio.Event):
        self.model = model
        self.index = index
        self.changed = changed
        self.task: asyncio.Task[None] | None = None
        self.pid: int | None = None
        self.phase = "cold"
        self.session: aiohttp.ClientSession | None = None
        self.last_error: str | None = None
        self.active: Counter[str] = Counter()
        self.calls: Counter[str] = Counter()
        self.restarts = 0
        self.ready_at = 0.0
        self.verified: Fingerprint | None = None

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        self.changed.set()

    @property
    def in_flight(self) -> int:
        return self.active.total()

    def info(self, admin: bool = False, service: str | None = None) -> dict:
        row = {
            "replica": self.index,
            "state": self.phase,
            "active": self.in_flight if service is None else self.active[service],
            "calls": self.calls.total() if service is None else self.calls[service],
            "restarts": self.restarts,
            "last_error": self.last_error,
        }
        if admin:
            row.update(
                pid=self.pid, device=self.model.devices[self.index] if self.model.devices else None
            )
        return row

    async def _healthy(self, policy: Serving, *, startup: bool = False) -> bool:
        assert self.session
        try:
            async with asyncio.timeout(policy.health_timeout_ms / 1000):
                async with self.session.get(LOCAL_URL + "/health", allow_redirects=False) as r:
                    if r.status != 200 or (await r.json()).get("status") != "ok":
                        return False
                if startup:
                    async with self.session.get(
                        LOCAL_URL + "/v1/models", allow_redirects=False
                    ) as r:
                        if r.status != 200:
                            return False
                        return any(m.get("id") == self.model.name for m in (await r.json())["data"])
                return True
        except (TimeoutError, aiohttp.ClientError, KeyError, AttributeError, TypeError, ValueError):
            return False

    async def _monitor(self, proc: asyncio.subprocess.Process, policy: Serving) -> str:
        assert proc.stdout
        try:
            async with asyncio.timeout(policy.startup_timeout_s):
                raw = await proc.stdout.readline()
                if not raw.strip().isdigit():
                    return "launch_failed"
                self.pid = int(raw)
                while proc.returncode is None:
                    if await self._healthy(policy, startup=True):
                        break
                    await asyncio.sleep(0.1)
                else:
                    return "load_failed"
        except TimeoutError:
            return "startup_timeout"
        self.ready_at = time.monotonic()
        self.last_error = None
        self.set_phase("ready")
        log.info("Ready: %s[%s] pid=%s", self.model.name, self.index, self.pid)
        failed = 0
        while proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=policy.health_interval_ms / 1000)
                break
            except TimeoutError:
                if await self._healthy(policy):
                    failed = 0
                    if self.phase != "ready":
                        self.set_phase("ready")
                    continue
                failed += 1
                self.set_phase("unhealthy")
                if failed >= policy.failure_threshold:
                    return "health_failed"
        return "process_exited"

    async def _generation(self, binary: Path, path: Path, policy: Serving) -> str:
        # Pin every lazy load and recovery to the file verified at gateway startup.
        # An intentional weight update requires a fresh gateway preflight.
        if self.verified is None or await asyncio.to_thread(fingerprint, path) != self.verified:
            return "model_changed"
        # Short paths also fit macOS's Unix socket name limit. No listener on a TCP port.
        with tempfile.TemporaryDirectory(prefix="rsg-", dir="/tmp") as folder:
            sock = Path(folder) / "model.sock"
            key = secrets.token_urlsafe(32)
            env = {k: os.environ[k] for k in PASSTHROUGH if k in os.environ}
            env.update(HOME=folder, TMPDIR=folder, LLAMA_API_KEY=key)
            args = command(binary, path, sock, self.model, self.index)
            spawn = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    sys.executable,
                    "-I",
                    str(GUARD),
                    str(policy.shutdown_timeout_s),
                    str(os.getpid()),
                    *args,
                    cwd=folder,
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
            )
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                await terminate(await spawn, policy.shutdown_timeout_s)
                raise
            try:
                async with aiohttp.ClientSession(
                    connector=aiohttp.UnixConnector(path=str(sock), limit=0),
                    timeout=aiohttp.ClientTimeout(total=None),
                    headers={"Authorization": f"Bearer {key}"},
                    cookie_jar=aiohttp.DummyCookieJar(),
                    trust_env=False,
                ) as session:
                    self.session = session
                    try:
                        return await self._monitor(proc, policy)
                    finally:
                        self.session = None
                        self.set_phase("stopping")
            finally:
                await terminate(proc, policy.shutdown_timeout_s)
                self.pid = None

    async def supervise(self, binary: Path, path: Path, policy: Serving) -> None:
        failures = 0
        while True:
            self.ready_at = 0
            self.set_phase("starting")
            try:
                problem = await self._generation(binary, path, policy)
            except OSError:
                problem = "spawn_failed"
            self.last_error = problem
            if self.ready_at and time.monotonic() - self.ready_at >= 60:
                failures = 0
            delay = min(policy.max_backoff_ms, policy.restart_backoff_ms * 2 ** min(failures, 20))
            failures += 1
            self.set_phase("backoff")
            log.warning(
                "Restarting %s[%s] in %dms (%s)", self.model.name, self.index, delay, problem
            )
            await asyncio.sleep(delay / 1000)
            self.restarts += 1

    def start(self, binary: Path, path: Path, policy: Serving) -> None:
        self.set_phase("starting")
        self.task = asyncio.create_task(self.supervise(binary, path, policy))

    async def stop(self, phase: str) -> None:
        if self.task:
            # Do not interrupt a process reaper that is already running.
            if self.phase == "stopping":
                await self.changed_from_stopping()
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.set_phase(phase)

    async def changed_from_stopping(self) -> None:
        while self.phase == "stopping" and self.task and not self.task.done():
            self.changed.clear()
            await self.changed.wait()

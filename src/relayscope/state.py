"""Single-event-loop state. No network operation runs inside a state transition."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from .config import Settings, Target

log = logging.getLogger("relayscope")
Record = dict[str, Any]


@dataclass(frozen=True)
class Ticket:
    epoch: int
    probe: bool


@dataclass
class Circuit:
    failures: int = 0
    next_try: float = 0
    probe_until: float = 0
    epoch: int = 0

    def acquire(self, now: float, deadline: float) -> Ticket | None:
        if max(self.next_try, self.probe_until) > now:
            return None
        probe = bool(self.next_try)
        if probe:
            self.epoch += 1
            self.probe_until = deadline + 1
        return Ticket(self.epoch, probe)

    def settle(
        self,
        ticket: Ticket,
        health: str,
        now: float,
        threshold: int,
        cooldown: float,
        retry_after: float = 0,
    ) -> None:
        # An older successful call cannot close a newly opened circuit.
        if ticket.epoch != self.epoch:
            return
        if ticket.probe:
            self.probe_until = 0
            self.epoch += 1
        if health == "success":
            self.failures = 0
            self.next_try = 0
        elif health == "failure" and threshold:
            self.failures += 1
            if ticket.probe or self.failures >= threshold or retry_after > 0:
                self.next_try = now + (retry_after or cooldown)
                self.epoch += 1


class Cache:
    """Bound by bytes and entries. The key never contains raw text."""

    def __init__(self, max_items: int = 128, max_bytes: int = 8 * 1024**2):
        self.entries: OrderedDict[bytes, tuple[float, bytes]] = OrderedDict()
        self.size = 0
        self.max_items = max_items
        self.max_bytes = max_bytes

    @staticmethod
    def key(service: str, body: Record) -> bytes:
        return hashlib.sha256(json.dumps([service, body], sort_keys=True).encode()).digest()

    def get(self, key: bytes, now: float) -> bytes | None:
        entry = self.entries.get(key)
        if entry is None:
            return None
        if entry[0] <= now:
            self.size -= len(self.entries.pop(key)[1])
            return None
        self.entries.move_to_end(key)
        return entry[1]

    def put(self, key: bytes, body: bytes, until: float):
        if len(body) > self.max_bytes:
            return
        if key in self.entries:
            self.size -= len(self.entries.pop(key)[1])
        self.entries[key] = (until, body)
        self.size += len(body)
        while len(self.entries) > self.max_items or self.size > self.max_bytes:
            self.size -= len(self.entries.popitem(last=False)[1][1])


@dataclass
class Trace:
    service: str
    route: str
    revision: str
    stream: bool
    started: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    steps: list[Record] = field(default_factory=list)
    outcome: str = "failed"
    error: str | None = None
    first_delta_ms: float | None = None
    cache: str = "bypass"

    def elapsed(self) -> float:
        return round(1000 * (time.monotonic() - self.started), 2)

    def step(self, target: Target, index: int, action: str) -> Record:
        item = {
            "name": target.name,
            "index": index,
            "action": action,
            "offset_ms": self.elapsed(),
            "result": "pending",
        }
        self.steps.append(item)
        return item

    def headers(self) -> dict[str, str]:
        steps = [s for s in self.steps if s["action"] != "skip"]
        name = self.steps[-1]["name"] if self.steps else ""
        return {
            "Cache-Control": "no-store",
            "X-Relay-Trace": self.id,
            "X-Relay-Revision": self.revision,
            "X-Relay-Model": name,
            **(
                {"X-Relay-Replica": str(steps[-1]["replica"])}
                if steps and "replica" in steps[-1]
                else {}
            ),
            "X-Relay-Path": ",".join(s["action"] for s in self.steps) or self.outcome,
            "X-Relay-Attempts": str(len(steps)),
            "X-Relay-Cache": self.cache,
        }


def capture_usage(step: Record, model: Target, raw: Any):
    if not isinstance(raw, dict):
        return
    prompt, completion = raw.get("prompt_tokens"), raw.get("completion_tokens")
    if not all(type(n) is int and 0 <= n < 1_000_000_000 for n in (prompt, completion)):
        return
    step["input_tokens"], step["output_tokens"] = prompt, completion
    if model.input_usd_per_million is not None and model.output_usd_per_million is not None:
        step["estimated_usd"] = round(
            (prompt * model.input_usd_per_million + completion * model.output_usd_per_million)
            / 1_000_000,
            12,
        )


METRICS = (
    "requests",
    "attempts",
    "primary",
    "retried",
    "recovered",
    "failed",
    "interrupted",
    "cancelled",
    "cached",
    "limited",
    "busy",
    "circuit_skips",
    "retries",
    "backup_calls",
    "input_tokens",
    "output_tokens",
    "estimated_usd",
    "unpriced_calls",
    "duration_ms",
)


class State:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.circuits: dict[tuple[str, str, int], Circuit] = {}
        self.traces: dict[str, deque[Record]] = {}
        self.quota: dict[str, tuple[int, int]] = {}
        self.stats: dict[str, Counter] = {}
        self.cache = Cache()
        self.in_flight = 0

    def consume(self, service: str, rpm: int, now: float) -> bool:
        if not rpm:
            return True
        minute = int(now // 60)
        last, used = self.quota.get(service, (minute, 0))
        if minute > last:
            used = 0
        if used >= rpm:
            return False
        self.quota[service] = max(last, minute), used + 1
        return True

    def record(self, trace: Trace):
        # Explicit allowlist. Never store inputs, answers, keys, URLs or exception messages.
        row = {
            "id": trace.id,
            "service": trace.service,
            "route": trace.route,
            "revision": trace.revision,
            "started_at": trace.started_at,
            "elapsed_ms": trace.elapsed(),
            "first_delta_ms": trace.first_delta_ms,
            "stream": trace.stream,
            "cache": trace.cache,
            "outcome": trace.outcome,
            "error": trace.error,
            "steps": trace.steps,
        }
        self.traces.setdefault(trace.service, deque(maxlen=100)).appendleft(row)
        stats = self.stats.setdefault(trace.service, Counter())
        stats["requests"] += 1
        stats[trace.outcome] += 1
        stats["duration_ms"] += row["elapsed_ms"]
        for step in trace.steps:
            if step["action"] == "skip":
                stats["circuit_skips"] += 1
                continue
            stats["attempts"] += 1
            if step["action"] == "retry":
                stats["retries"] += 1
            if step["index"]:
                stats["backup_calls"] += 1
            for key in ("input_tokens", "output_tokens", "estimated_usd"):
                stats[key] += step.get(key, 0)
            if "estimated_usd" not in step:
                stats["unpriced_calls"] += 1
        if self.settings.log_requests:
            log.info(json.dumps(row, ensure_ascii=False, separators=(",", ":")))

    def history(self, service: str) -> Record:
        now = time.monotonic()
        circuits = [
            {
                "route": route,
                "index": index,
                "failures": breaker.failures,
                "probe_active": breaker.probe_until > now,
                "retry_in_ms": max(
                    0, round(1000 * (max(breaker.next_try, breaker.probe_until) - now))
                ),
            }
            for (owner, route, index), breaker in self.circuits.items()
            if owner == service
        ]
        return {
            "service": service,
            "revision": self.settings.revision,
            "stats": {key: self.stats.get(service, {}).get(key, 0) for key in METRICS},
            "circuits": circuits,
            "traces": list(self.traces.get(service, [])),
        }

    def metrics(self, service: str) -> str:
        stats = self.stats.get(service, Counter())
        return "".join(
            f"# TYPE relayscope_{key}_total counter\n"
            f'relayscope_{key}_total{{service="{service}"}} {stats[key]}\n'
            for key in METRICS
        )

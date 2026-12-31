"""Launch RelayScope Gateway with a single YAML file."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import aiohttp
from aiohttp import web

from . import __version__
from .artifacts import find_runtime, prepare
from .config import ConfigError, load_config
from .demo import run_demo
from .server import create_app

EXAMPLE = """models:
  - name: qwen2.5:3b
    url: http://127.0.0.1:11434/v1
  - name: llama-3.2-3b-instruct
    url: http://127.0.0.1:1234/v1
"""


def loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def control(args: argparse.Namespace) -> None:
    if not loopback(args.host):
        raise ConfigError("control commands require a loopback host")
    host = f"[{args.host}]" if ":" in args.host else args.host
    key = os.environ.get("RELAY_ADMIN_KEY")
    url = f"http://{host}:{args.port}"
    method = "GET"
    if args.status:
        url += "/admin/models" if key else "/v1/serving"
        key = key or os.environ.get("RELAY_SERVICE_KEY")
    else:
        if not key:
            raise ConfigError("set RELAY_ADMIN_KEY for model controls")
        action = next(k for k in ("start", "stop", "restart") if getattr(args, k))
        name = getattr(args, action)
        if any(c in name for c in "/?#%") or name in {".", ".."}:
            raise ConfigError("invalid model name")
        url += f"/admin/models/{name}/{action}"
        method = "POST"
    headers = {"Authorization": "Bearer " + key} if key else {}
    async with aiohttp.ClientSession(trust_env=False) as client:
        async with client.request(method, url, headers=headers, allow_redirects=False) as r:
            if r.status not in {200, 202}:
                raise ConfigError(f"control request returned HTTP {r.status}; check admin settings")
            print(json.dumps(await r.json(), indent=2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="relayscope-gateway",
        description="RelayScope Gateway: serve GGUF models and route chat requests.",
    )
    parser.add_argument("file", nargs="?", help="YAML path (default: gateway.yaml)")
    parser.add_argument("-c", "--config", help="alternate YAML path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--version", action="version", version=f"RelayScope Gateway {__version__}")
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="explicitly allow an unprotected non-loopback listener",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--setup",
        action="store_true",
        help="prepare pinned llama.cpp and configured GGUF files, then exit",
    )
    mode.add_argument(
        "--devices", action="store_true", help="list devices supported by the local llama-server"
    )
    mode.add_argument(
        "--status", action="store_true", help="show model replica status on a running local gateway"
    )
    for action in ("start", "stop", "restart"):
        mode.add_argument(
            "--" + action, metavar="NAME", help=f"{action} a managed model with RELAY_ADMIN_KEY"
        )
    mode.add_argument(
        "--check", action="store_true", help="validate YAML and environment, without network calls"
    )
    mode.add_argument(
        "--init",
        action="store_true",
        help="write a starter YAML without overwriting an existing file",
    )
    mode.add_argument(
        "--demo", action="store_true", help="exercise local HTTP retry and fallback, then exit"
    )
    args = parser.parse_args(argv)
    if args.file and args.config:
        parser.error("Use one config path")
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    if args.demo:
        asyncio.run(run_demo())
        return
    path = Path(args.config or args.file or "gateway.yaml")
    logging.basicConfig(format="%(message)s", level=logging.INFO, stream=sys.stderr)
    try:
        if args.devices:
            subprocess.run([str(find_runtime()), "--list-devices"], check=True, timeout=30)
            return
        if args.status or args.start or args.stop or args.restart:
            asyncio.run(control(args))
            return
        if args.init:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(EXAMPLE)
            print(f"Created {path}")
            return
        settings = load_config(path)
        if args.setup:
            prepare(settings, install=True)
            print(f"Ready. Start with: relayscope-gateway {path}")
            return
    except (
        OSError,
        ConfigError,
        subprocess.SubprocessError,
        aiohttp.ClientError,
        tarfile.TarError,
    ) as exc:
        parser.error(str(exc))
    if args.check:
        for name, targets in settings.groups().items():
            print(name, "->", " -> ".join(m.name for m in targets))
        print("OK")
        return
    if not (loopback(args.host) or settings.services or args.allow_unauthenticated):
        parser.error(
            "Configure services before binding a non-loopback host or explicitly use --allow-unauthenticated"
        )
    try:
        web.run_app(
            create_app(settings),
            host=args.host,
            port=args.port,
            access_log=None,
            handler_cancellation=True,
            shutdown_timeout=settings.serving.shutdown_timeout_s,
            print=lambda text: print(text, flush=True),
        )
    except (OSError, ConfigError) as exc:
        parser.error(str(exc))

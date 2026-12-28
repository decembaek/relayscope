"""Launch RelayScope with a single YAML file."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import sys
from pathlib import Path

from aiohttp import web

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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="relayscope", description="Run a YAML-configured chat gateway."
    )
    parser.add_argument("file", nargs="?", help="YAML path (default: gateway.yaml)")
    parser.add_argument("-c", "--config", help="alternate YAML path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="explicitly allow an unprotected non-loopback listener",
    )
    mode = parser.add_mutually_exclusive_group()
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
    if args.demo:
        asyncio.run(run_demo())
        return
    path = Path(args.config or args.file or "gateway.yaml")
    try:
        if args.init:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(EXAMPLE)
            print(f"Created {path}")
            return
        settings = load_config(path)
    except (OSError, ConfigError) as exc:
        parser.error(str(exc))
    if args.check:
        for name, targets in settings.groups().items():
            print(name, "->", " -> ".join(m.name for m in targets))
        print("OK")
        return
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    if not (loopback(args.host) or settings.services or args.allow_unauthenticated):
        parser.error(
            "Configure services before binding a non-loopback host or explicitly use --allow-unauthenticated"
        )
    logging.basicConfig(format="%(message)s", level=logging.INFO, stream=sys.stderr)
    web.run_app(
        create_app(settings),
        host=args.host,
        port=args.port,
        access_log=None,
        handler_cancellation=True,
        shutdown_timeout=5,
        print=lambda text: print(text, flush=True),
    )

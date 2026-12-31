#!/usr/bin/env python3
"""Only for process lifecycle tests. Never selected by production settings."""

import argparse
import http.server
import json
import os
import signal
import socketserver
import time
from pathlib import Path

parser = argparse.ArgumentParser()
for arg in ("-m", "--alias", "--host", "--device", "--gpu-layers", "--parallel"):
    parser.add_argument(arg)
args, _ = parser.parse_known_args()
marker = Path(args.m).with_suffix(".flag")
if args.alias == "exit":
    raise SystemExit(31)
if args.alias == "sleep":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(20)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, obj, status=200, stream=False):
        wire = obj if stream else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    def do_GET(self):
        if self.path == "/health":
            if marker.exists() and marker.read_text() == "unhealthy":
                return self.reply({"status": "loading"}, 503)
            return self.reply({"status": "ok"})
        model = "unknown" if args.alias == "mismatch" else args.alias
        self.reply({"data": [{"id": model}]})

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + os.environ["LLAMA_API_KEY"]:
            return self.reply({}, 401)
        assert self.path == "/v1/chat/completions"
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert data["model"] == args.alias
        if "SHOULD_NOT_LEAK" in os.environ or "LLAMA_ARG_HOST" in os.environ:
            return self.reply({}, 400)
        if data.get("stream"):
            payload = {
                "choices": [{"index": 0, "delta": {"content": "active"}, "finish_reason": None}]
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode())
            self.wfile.flush()
            until = time.monotonic() + 8
            while marker.exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.wfile.write(
                b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            )
            return
        if data["messages"][0]["content"] == "exit_now":
            os._exit(5)
        value = f"{args.alias}:{args.device}:{args.gpu_layers}:{os.getpid()}"
        self.reply(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": value},
                        "finish_reason": "stop",
                    }
                ]
            }
        )


with Server(args.host, Handler) as server:
    server.serve_forever()

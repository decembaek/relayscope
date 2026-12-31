"""Small POSIX child guard. EOF on the private pipe also covers a killed gateway."""

import os
import select
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path


def cleanup_orphan_socket() -> None:
    """Only remove our own private socket and its empty parent after abrupt parent death."""
    folder = Path.cwd()
    if folder.parent != Path("/tmp").resolve() or not folder.name.startswith("rsg-"):
        return
    sock = folder / "model.sock"
    if sock.is_socket():
        sock.unlink()
    folder.rmdir()


def run() -> int:
    grace = int(sys.argv[1])
    parent = int(sys.argv[2])
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with subprocess.Popen(
        sys.argv[3:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ) as server:
        try:
            print(server.pid, flush=True)
            while not stopping and server.poll() is None:
                if select.select([sys.stdin], [], [], 0.1)[0]:
                    break
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    server.kill()
            returncode = server.wait()
    if os.getppid() != parent:
        with suppress(OSError):
            cleanup_orphan_socket()
    return 0 if returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(run())

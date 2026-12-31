"""Prepare verified local files explicitly. Serving never downloads executables or weights."""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import platform
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .config import ConfigError, Settings

log = logging.getLogger("relayscope.setup")
RELEASE = "b13368"
# Release assets from https://github.com/ggml-org/llama.cpp/releases/tag/b13368
PACKAGES = {
    ("Darwin", "arm64"): (
        "macos-arm64",
        "615d610946ca893197d29d6fe4fced29db4a65aafc06c6883617902cdf8b066c",
    ),
    ("Linux", "x86_64"): (
        "ubuntu-x64",
        "20bc773e5520fd593df1cd7f51d9845f4b7e565296fbda940db739727358ba83",
    ),
    ("Linux", "aarch64"): (
        "ubuntu-arm64",
        "d8d87879ea308f4f3e6bfcd2ed2b913e39da20d1da890958607be6aa51494580",
    ),
}
BLOCK = 2**20


class TLSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or not target.hostname or target.username is not None:
            raise ConfigError("unsafe download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: Path, digest: str, *, gguf: bool = True) -> None:
    """Verify a private temporary file before atomically publishing it without replacement."""
    limit = (256 * 1024 if gguf else 256) * BLOCK
    dest.parent.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(TLSRedirect())
    actual = hashlib.sha256()
    size = 0
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".relay-download-") as tmp:
        part = Path(tmp) / "payload"
        try:
            with opener.open(url, timeout=90) as r, part.open("xb") as out:
                if r.status != 200 or r.headers.get("Content-Range"):
                    raise ConfigError("expected a complete download")
                while block := r.read(BLOCK):
                    size += len(block)
                    if size > limit:
                        raise ConfigError("download exceeds the file limit")
                    actual.update(block)
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
        except ConfigError:
            raise
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
            raise ConfigError(f"download failed for {dest.name} ({type(exc).__name__})") from None
        if actual.hexdigest() != digest:
            raise ConfigError(f"SHA-256 mismatch for {dest.name}")
        if gguf:
            check_gguf(part, None)
        part.chmod(0o600)
        try:
            os.link(part, dest)
        except FileExistsError:
            raise ConfigError(f"{dest.name} already exists; refusing to overwrite it") from None


def check_gguf(path: Path, digest: str | None) -> None:
    if not path.is_file():
        raise ConfigError(f"missing GGUF file {path}; run --setup or supply a local file")
    with path.open("rb") as f:
        header = f.read(24)
        if len(header) != 24 or header[:4] != b"GGUF":
            raise ConfigError(f"invalid GGUF header for {path.name}")
        if digest:
            f.seek(0)
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                raise ConfigError(f"SHA-256 mismatch for {path.name}; file was not changed")


def unpack_runtime(archive: Path, root: Path) -> None:
    """Extract only the server, its own libraries and licenses from a pinned archive."""
    root.mkdir(mode=0o700)
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            if member.isdir():
                continue
            parts = member.name.removeprefix("./").split("/")
            if len(parts) != 2 or parts[0] != f"llama-{RELEASE}":
                raise ConfigError("unexpected runtime archive path")
            name = parts[1]
            if not re.fullmatch(r"llama-server|lib[\w.+-]+|LICENSE[\w.-]*", name):
                continue
            target = root / name
            if member.issym() and re.fullmatch(r"lib[\w.+-]+", member.linkname):
                target.symlink_to(member.linkname)
            elif member.isfile():
                with bundle.extractfile(member) as source, target.open("xb") as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o700 if name == "llama-server" else 0o600)
            else:
                raise ConfigError("unsupported runtime archive entry")
    if not (root / "llama-server").is_file():
        raise ConfigError("runtime archive is missing llama-server")


def find_runtime(*, install: bool = False) -> Path:
    if os.name != "posix":
        raise ConfigError("managed serving needs macOS or Linux with Unix sockets")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    directory = cache / "relayscope-gateway" / RELEASE / platform.machine()
    engine = directory / "llama-server"
    selected = os.environ.get("RELAY_LLAMA_SERVER")
    if selected:
        engine = Path(selected).expanduser()
    elif not engine.exists() and install:
        package = PACKAGES.get((platform.system(), platform.machine()))
        if not package:
            raise ConfigError("set RELAY_LLAMA_SERVER to a compatible executable on this platform")
        flavor, digest = package
        name = f"llama-{RELEASE}-bin-{flavor}.tar.gz"
        url = f"https://github.com/ggml-org/llama.cpp/releases/download/{RELEASE}/{name}"
        log.info("Installing pinned llama.cpp %s (%s)", RELEASE, flavor)
        directory.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
            archive = Path(tmp) / name
            download(url, archive, digest, gguf=False)
            staged = Path(tmp) / "runtime"
            unpack_runtime(archive, staged)
            if directory.exists():
                raise ConfigError("runtime cache exists but is incomplete")
            staged.rename(directory)
    elif not engine.exists() and (found := shutil.which("llama-server")):
        engine = Path(found)
    if not engine.is_file() or not os.access(engine, os.X_OK):
        raise ConfigError("llama-server unavailable; run --setup or set RELAY_LLAMA_SERVER")
    return engine.resolve()


Fingerprint = tuple[int, int, int, int, int]


def fingerprint(path: Path) -> Fingerprint:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def prepare(
    settings: Settings,
    *,
    install: bool = False,
    snapshots: dict[str, Fingerprint] | None = None,
) -> Path | None:
    local = settings.local_models()
    if not local:
        if install:
            raise ConfigError("--setup needs a runtime: llama-cpp model")
        return None
    engine = find_runtime(install=install)
    verified: dict[tuple[Path, str | None], Fingerprint] = {}
    for model in local:
        path = settings.path_for(model)
        if install and not path.exists() and model.download_url and model.sha256:
            log.info("Downloading %s to %s", model.name, path.name)
            download(model.download_url, path, model.sha256)
        key = (path, model.sha256)
        if key not in verified:
            before = fingerprint(path) if path.is_file() else None
            check_gguf(path, model.sha256)
            if before is None or before != fingerprint(path):
                raise ConfigError(f"{model.name}: GGUF changed during verification")
            verified[key] = before
        if snapshots is not None:
            snapshots[model.name] = verified[key]
        if (
            model.memory_mib
            and model.memory_mib * BLOCK < path.stat().st_size + model.cache_ram_mib * BLOCK
        ):
            raise ConfigError(f"{model.name}: memory_mib must cover weights and prompt cache")
        if install:
            log.info("Verified %s (%.1f MiB)", model.name, path.stat().st_size / BLOCK)
    return engine

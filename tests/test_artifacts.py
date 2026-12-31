import hashlib
import io
import tarfile
from pathlib import Path

import pytest
import yaml

from relayscope import artifacts
from relayscope.artifacts import RELEASE, check_gguf, download, prepare, unpack_runtime
from relayscope.config import ConfigError, load_config, parse_config

GGUF = b"GGUF" + bytes(256)
DIGEST = hashlib.sha256(GGUF).hexdigest()
MODEL = {"name": "qwen", "runtime": "llama-cpp", "model_path": "./models/a.gguf"}
URL = "https://models.example/a.gguf"


def config(models, **settings):
    return parse_config(yaml.safe_dump({"models": models, **settings}))


def test_minimal_local_and_legacy_url_models():
    s = config(
        [
            {**MODEL, "gpu_layers": 32, "auto_start": True, "replicas": 1},
            {"name": "other", "url": "http://localhost:11555/v1"},
        ]
    )
    assert list(s.groups()) == ["chat", "qwen"]
    assert s.groups()["qwen"][0] is s.groups()["chat"][0]
    assert len(s.local_models()) == 1
    assert load_config("local.yaml").models[0].gpu_layers == "auto"


@pytest.mark.parametrize(
    "bad",
    [
        {"model_path": "file.exe"},
        {"name": "name,other"},
        {"name": "../model"},
        {"name": "-help"},
        {"runtime": "shell"},
        {"url": "https://unused.test"},
        {"api_key_env": "UNSET"},
        {"replicas": 0},
        {"replicas": 9},
        {"auto_start": "true"},
        {"gpu_layers": -5},
        {"gpu_layers": True},
        {"devices": ["CUDA0", "CUDA1"]},
        {"devices": ["MTL0"], "gpu_layers": 0},
        {"devices": ["--device"]},
        {"ctx_size": 512, "parallel": 3},
        {"threads": 0},
        {"idle_timeout_s": -1},
        {"download_url": URL},
        {"download_url": "http://example.org/a", "sha256": DIGEST},
        {"download_url": "https://a:key@host/a", "sha256": DIGEST},
        {"download_url": URL + "?key=private", "sha256": DIGEST},
        {"sha256": "broken"},
        {"args": ["--listen"]},
    ],
)
def test_invalid_managed_definition(bad):
    with pytest.raises(ConfigError):
        config([{**MODEL, **bad}])


def test_reserved_routes_and_budget():
    with pytest.raises(ConfigError):
        config([MODEL, {**MODEL, "route": "other"}])
    with pytest.raises(ConfigError):
        config([MODEL, {"name": "remote", "url": "http://a", "route": "qwen"}])
    with pytest.raises(ConfigError, match="memory_mib"):
        config([MODEL], serving={"memory_budget_mib": 2})
    with pytest.raises(ConfigError, match="exceed"):
        config([{**MODEL, "replicas": 2, "memory_mib": 2}], serving={"memory_budget_mib": 3})
    with pytest.raises(ConfigError):
        config([MODEL], serving={"restart_backoff_ms": 100, "max_backoff_ms": 1})


def test_separate_admin_key(monkeypatch):
    monkeypatch.setenv("KEY", "top-secret-" * 3)
    with pytest.raises(ConfigError, match="separate"):
        config(
            [MODEL], services=[{"id": "only", "key_env": "KEY"}], serving={"admin_key_env": "KEY"}
        )
    s = config([MODEL], serving={"admin_key_env": "KEY"})
    assert "top-secret" not in s.model_dump_json() + repr(s)


class Response(io.BytesIO):
    status = 200
    headers = {}


def test_verified_atomic_download_and_no_clobber(tmp_path, monkeypatch):
    monkeypatch.setattr(
        artifacts.urllib.request.OpenerDirector, "open", lambda *a, **kw: Response(GGUF)
    )
    destination = tmp_path / "private/model.gguf"
    with pytest.raises(ConfigError, match="mismatch"):
        download(URL, destination, "a" * 64)
    assert not destination.exists() and not list(destination.parent.iterdir())
    download(URL, destination, DIGEST)
    check_gguf(destination, DIGEST)
    destination.write_bytes(b"existing")
    with pytest.raises(ConfigError, match="overwrite"):
        download(URL, destination, DIGEST)
    assert destination.read_bytes() == b"existing"
    with pytest.raises(ConfigError, match="GGUF"):
        check_gguf(destination, None)
    with pytest.raises(ConfigError, match="redirect"):
        artifacts.TLSRedirect().redirect_request(None, None, 302, "", {}, "http://unsafe.invalid")


def test_prepare_resolves_against_yaml_and_never_downloads_on_startup(tmp_path, monkeypatch):
    f = tmp_path / "configs/file.yaml"
    f.parent.mkdir()
    f.write_text(yaml.safe_dump({"models": [{**MODEL, "download_url": URL, "sha256": DIGEST}]}))
    s = load_config(f)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(artifacts, "find_runtime", lambda **kw: Path("llama-server"))
    calls = []

    def fake(url, path, digest):
        calls.append(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(GGUF)

    monkeypatch.setattr(artifacts, "download", fake)
    with pytest.raises(ConfigError, match="missing"):
        prepare(s)
    assert calls == []
    prepare(s, install=True)
    prepare(s, install=True)
    assert calls == [URL]
    path = f.parent / "models/a.gguf"
    assert s.path_for(s.models[0]) == path
    path.write_bytes(GGUF + b"junk")
    with pytest.raises(ConfigError, match="SHA-256"):
        prepare(s, install=True)
    assert calls == [URL]


def test_archive_only_installs_runtime_files(tmp_path):
    def create(target):
        arc = tmp_path / "runtime.tar.gz"
        with tarfile.open(arc, "w:gz") as archive:
            for name in ["llama-server", "other", "libtest.so"]:
                info = tarfile.TarInfo(f"llama-{RELEASE}/{name}")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            info = tarfile.TarInfo(f"llama-{RELEASE}/libtest.so.1")
            info.type = tarfile.SYMTYPE
            info.linkname = target
            archive.addfile(info)
        return arc

    root = tmp_path / "good"
    unpack_runtime(create("libtest.so"), root)
    assert (root / "libtest.so.1").read_bytes() == b"x"
    assert (root / "llama-server").stat().st_mode & 0o100
    assert not (root / "other").exists()
    with pytest.raises(ConfigError):
        unpack_runtime(create("../other"), tmp_path / "bad")

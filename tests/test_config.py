import pytest

from relayscope.cli import main
from relayscope.config import ConfigError, load_config, parse_config

YAML = """models:
  - name: primary:latest
    url: http://localhost:8080/
  - model: vendor/second
    url: https://standby.invalid/v1/
  - name: third
    url: http://[::1]:5000/prefix/v1/chat/completions
"""


def test_only_model_and_url_are_required():
    entries = parse_config(YAML).groups()["chat"]
    assert [m.url for m in entries] == [
        "http://localhost:8080/v1/chat/completions",
        "https://standby.invalid/v1/chat/completions",
        "http://[::1]:5000/prefix/v1/chat/completions",
    ]
    assert entries[0].headers() == {}
    assert entries[1].name == "vendor/second"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "models: []",
        "models: [foo]",
        "models: [{name: a}]",
        YAML + "models: []",
        YAML + "policy: {retries: -1}",
        YAML + "policy: {timeout_ms: 0}",
        YAML + "policy: {retreis: 1}",
        YAML + "policy: {rpm: 'ten'}",
        YAML + "extra: true",
        YAML + "labels: {unknown: [YES1,NO1]}",
        YAML + "labels: {chat: [A,A]}",
        YAML.replace("primary:latest", "bad name"),
        YAML.replace("http://localhost:8080/", "http://x:65536"),
        YAML.replace("http://localhost:8080/", "file:///tmp/a"),
        YAML.replace("http://localhost:8080/", "http://operator:pw@site.invalid"),
        YAML.replace("http://localhost:8080/", "http://x/v1?secret=a"),
        YAML.replace("http://localhost:8080/", "http://x/v1#secret"),
        YAML + "  - name: primary:latest\n    url: http://localhost:8080/v1\n",
        YAML + "  - &item {name: a, url: http://localhost}\n  - *item",
        "!!python/object:module.Class {}",
        "x" * 131073,
    ],
)
def test_invalid_yaml_fails_closed(bad):
    with pytest.raises(ConfigError):
        parse_config(bad)


def test_secrets_and_startup_validation(monkeypatch):
    config = YAML + "    api_key_env: TEST_API_TOKEN\n"
    monkeypatch.delenv("TEST_API_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="TEST_API_TOKEN"):
        parse_config(config)
    monkeypatch.setenv("TEST_API_TOKEN", "provider-string-private")
    value = parse_config(config)
    assert "provider-string-private" not in repr(value) + value.model_dump_json()
    assert value.models[-1].headers()["Authorization"] == "Bearer provider-string-private"
    with pytest.raises(ConfigError) as err:
        parse_config(YAML + "    api_key: private-should-not-leak")
    assert "private-should-not-leak" not in str(err.value)


def test_no_two_clients_share_the_same_key(monkeypatch):
    monkeypatch.setenv("A", "a" * 25)
    monkeypatch.setenv("B", "a" * 25)
    with pytest.raises(ConfigError):
        parse_config(YAML + "services: [{id: one, key_env: A},{id: two, key_env: B}]")


def test_cli_init_check_and_loopback(tmp_path, capsys):
    path = str(tmp_path / "example.yaml")
    main(["--init", path])
    main(["--check", "-c", path])
    assert "OK" in capsys.readouterr().out
    assert load_config(path).models == load_config("gateway.yaml").models
    with pytest.raises(SystemExit):
        main([path, "--init"])
    with pytest.raises(SystemExit):
        main([path, "--host", "0.0.0.0"])


def test_documented_configs(monkeypatch):
    for k in ["SUPPORT_RELAY_KEY", "CATALOG_RELAY_KEY", "BACKUP_API_KEY"]:
        monkeypatch.setenv(k, k + "-example")
    assert len(load_config("examples/advanced.yaml").models) == 4
    assert len(load_config("examples/ollama.yaml").models) == 2

"""Load a bounded YAML document and resolve credentials once, at startup."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    SecretStr,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,95}$")]
EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
Millis = Annotated[int, Field(ge=1, le=600_000)]
Retries = Annotated[int, Field(ge=0, le=4)]
RPM = Annotated[int, Field(ge=0, le=1_000_000)]


class ConfigError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    """A typo must not silently override an earlier URL or policy."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            name = self.construct_object(key, deep=deep)
            if not isinstance(name, str) or name in seen:
                raise ConfigError(f"Line {key.start_mark.line + 1}: duplicate or non-string key")
            seen.add(name)
        return super().construct_mapping(node, deep=deep)

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ConfigError("YAML aliases are not supported")
        return super().compose_node(parent, index)


class Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


def secret(name: str, *, client: bool = False) -> SecretStr:
    value = os.environ.get(name, "")
    if not re.fullmatch(r"[!-~]{1,4096}", value) or (client and len(value) < 16):
        hint = " (at least 16 characters)" if client else ""
        raise ConfigError(f"Missing or invalid environment variable {name}{hint}")
    return SecretStr(value)


class Target(Strict):
    name: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[!-~]+$",
        validation_alias=AliasChoices("name", "model"),
    )
    route: Identifier = "chat"
    timeout_ms: Millis | None = None
    retries: Retries | None = None
    input_usd_per_million: float | None = Field(default=None, ge=0, le=10_000_000)
    output_usd_per_million: float | None = Field(default=None, ge=0, le=10_000_000)

    @model_validator(mode="after")
    def prices(self) -> Self:
        if (self.input_usd_per_million is None) != (self.output_usd_per_million is None):
            raise ValueError("specify both per-million prices or neither")
        return self


class Model(Target):
    """A pre-existing HTTP server. No lifecycle ownership."""

    url: str = Field(min_length=1, max_length=2048)
    api_key_env: EnvName | None = None
    _key: SecretStr | None = PrivateAttr(default=None)

    @field_validator("url")
    @classmethod
    def normalize(cls, value: str) -> str:
        try:
            url = urlsplit(value)
            valid = (
                url.scheme in {"http", "https"}
                and url.hostname
                and url.username is None
                and url.password is None
                and url.port != 0
                and not re.search(r"[\s\\?#\x00-\x1f\x7f]", value)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("use an http(s) base URL without credentials, query or fragment")
        base = value.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if not url.path.strip("/"):
            base += "/v1"
        return base + "/chat/completions"

    @model_validator(mode="after")
    def credentials(self) -> Self:
        if self.api_key_env:
            self._key = secret(self.api_key_env)
        return self

    def headers(self) -> dict[str, str]:
        if self._key is None:
            return {}
        return {"Authorization": "Bearer " + self._key.get_secret_value()}


Device = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.:-]{0,47}$")]


class LocalModel(Target):
    """One model definition owns a pool, shared by the route and its direct name."""

    runtime: Literal["llama-cpp"]
    model_path: str = Field(min_length=1, max_length=4096)
    download_url: str | None = Field(default=None, max_length=2048)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    auto_start: bool = True
    idle_timeout_s: int = Field(default=0, ge=0, le=86400)
    replicas: int = Field(default=1, ge=1, le=8)
    gpu_layers: Annotated[int, Field(ge=0, le=10000)] | Literal["auto", "all"] = "auto"
    devices: list[Device] | None = Field(default=None, min_length=1, max_length=8)
    gpu_reserve_mib: int = Field(default=1024, ge=0, le=1_048_576)
    memory_mib: int | None = Field(default=None, ge=1, le=4_194_304)
    cache_ram_mib: int = Field(default=0, ge=0, le=1_048_576)
    ctx_size: int = Field(default=4096, ge=256, le=1_048_576)
    parallel: int = Field(default=1, ge=1, le=64)
    threads: int | None = Field(default=None, ge=1, le=1024)

    @model_validator(mode="after")
    def check_local(self) -> Self:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", self.name):
            raise ValueError("invalid local model name")
        if not self.model_path.lower().endswith(".gguf") or re.search(
            r"[\x00-\x1f]", self.model_path
        ):
            raise ValueError("model_path must name a GGUF file")
        if self.download_url is not None:
            url = urlsplit(self.download_url)
            if (
                not self.sha256
                or url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.port == 0
                or re.search(r"[\s\\?#\x00-\x1f\x7f]", self.download_url)
            ):
                raise ValueError("download_url requires a plain HTTPS URL and sha256")
        if self.devices is not None and (
            len(self.devices) != self.replicas
            or self.gpu_layers == 0
            or any(d.lower() == "none" for d in self.devices)
        ):
            raise ValueError("use one GPU device per replica, or gpu_layers: 0 without devices")
        if self.ctx_size < self.parallel * 256:
            raise ValueError("ctx_size must allow at least 256 tokens per slot")
        return self


def _kind(value: object) -> str:
    if isinstance(value, LocalModel) or (isinstance(value, dict) and "runtime" in value):
        return "managed"
    return "http"


Backend = Annotated[
    Annotated[Model, Tag("http")] | Annotated[LocalModel, Tag("managed")], Discriminator(_kind)
]


class Serving(Strict):
    startup_timeout_s: int = Field(default=120, ge=1, le=3600)
    health_interval_ms: Millis = 2000
    health_timeout_ms: Millis = 1500
    failure_threshold: int = Field(default=3, ge=1, le=50)
    restart_backoff_ms: Millis = 1000
    max_backoff_ms: Millis = 30000
    shutdown_timeout_s: int = Field(default=5, ge=1, le=120)
    memory_budget_mib: int | None = Field(default=None, ge=1, le=16_777_216)
    admin_key_env: EnvName | None = None
    _admin_key: SecretStr | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def validate_options(self) -> Self:
        if self.max_backoff_ms < self.restart_backoff_ms:
            raise ValueError("max_backoff_ms must cover restart_backoff_ms")
        if self.admin_key_env:
            self._admin_key = secret(self.admin_key_env, client=True)
        return self

    def admin_key(self) -> str | None:
        return self._admin_key.get_secret_value() if self._admin_key else None


class Service(Strict):
    id: Identifier
    key_env: EnvName
    routes: list[Identifier] | None = Field(default=None, min_length=1)
    rpm: RPM | None = None
    _key: SecretStr = PrivateAttr()

    @model_validator(mode="after")
    def credentials(self) -> Self:
        self._key = secret(self.key_env, client=True)
        return self

    def key(self) -> str:
        return self._key.get_secret_value()


class Policy(Strict):
    timeout_ms: Millis = 8_000
    deadline_ms: Millis = 30_000
    retries: Retries = 1
    backoff_ms: int = Field(default=75, ge=0, le=60_000)
    max_backoff_ms: int = Field(default=500, ge=0, le=60_000)
    circuit_failures: int = Field(default=2, ge=0, le=1000)
    cooldown_ms: Millis = 15_000
    cache_ttl_s: int = Field(default=0, ge=0, le=86400)
    rpm: RPM = 0
    max_in_flight: int = Field(default=64, ge=1, le=4096)


class Settings(Strict):
    models: list[Backend] = Field(min_length=1, max_length=128)
    policy: Policy = Field(default_factory=Policy)
    serving: Serving = Field(default_factory=Serving)
    services: list[Service] = Field(default_factory=list, max_length=128)
    labels: dict[Identifier, list[str]] = Field(default_factory=dict)
    revision: Identifier = "v1"
    log_requests: bool = False

    _base: Path = PrivateAttr(default_factory=Path.cwd)

    def path_for(self, model: LocalModel) -> Path:
        return self._base / Path(model.model_path).expanduser()

    def local_models(self) -> list[LocalModel]:
        return [m for m in self.models if isinstance(m, LocalModel)]

    def groups(self) -> dict[str, list[Backend]]:
        routes = defaultdict(list)
        for model in self.models:
            routes[model.route].append(model)
        for local in self.local_models():
            if local.name in routes and routes[local.name] != [local]:
                raise ValueError("local name conflicts with another route or model")
            routes[local.name] = [local]
        return dict(routes)

    @model_validator(mode="after")
    def validate_routes(self) -> Self:
        local = self.local_models()
        if len({m.name for m in local}) != len(local) or sum(m.replicas for m in local) > 32:
            raise ValueError("use unique local names and at most 32 replicas in total")
        if self.serving.admin_key() in {s.key() for s in self.services}:
            raise ValueError("use a separate admin key")
        budget = self.serving.memory_budget_mib
        if budget is not None:
            if any(m.memory_mib is None for m in local):
                raise ValueError("each managed replica needs memory_mib when setting a budget")
            eager = sum((m.memory_mib or 0) * m.replicas for m in local if m.auto_start)
            if eager > budget or any((m.memory_mib or 0) * m.replicas > budget for m in local):
                raise ValueError("models exceed memory_budget_mib")
        groups = self.groups()
        for targets in groups.values():
            if len(targets) > 8:
                raise ValueError("at most eight models per route")
            if len({(getattr(m, "url", None), m.name) for m in targets}) != len(targets):
                raise ValueError("duplicate model and URL within one route")
        if len({s.id for s in self.services}) != len(self.services) or len(
            {s.key() for s in self.services}
        ) != len(self.services):
            raise ValueError("each service needs a unique id and key")
        for service in self.services:
            if service.routes and not set(service.routes) <= groups.keys():
                raise ValueError("unknown service route")
        for route, labels in self.labels.items():
            if (
                route not in groups
                or not 2 <= len(labels) <= 64
                or len(set(labels)) != len(labels)
                or any(not x.strip() or x != x.strip() or len(x) > 80 for x in labels)
            ):
                raise ValueError("labels require a known route and 2–64 distinct trimmed strings")
        return self


def parse_config(text: str | bytes) -> Settings:
    if len(text) > 131_072:
        raise ConfigError("YAML configuration is larger than 128 KiB")
    try:
        data = yaml.load(text, Loader=UniqueLoader)
        return Settings.model_validate(data)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        location = ".".join(map(str, error["loc"])) or "config"
        raise ConfigError(f"{location}: {error['msg']}") from None
    except (yaml.YAMLError, RecursionError, UnicodeError) as exc:
        mark = getattr(exc, "problem_mark", None)
        hint = f" at line {mark.line + 1}" if mark else ""
        raise ConfigError("Invalid YAML" + hint) from None


def load_config(path: str | Path) -> Settings:
    with Path(path).open("rb") as src:
        settings = parse_config(src.read(131_073))
    settings._base = Path(path).resolve().parent
    return settings

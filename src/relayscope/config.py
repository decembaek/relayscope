"""Load a bounded YAML document and resolve credentials once, at startup."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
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


class Model(Strict):
    name: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[!-~]+$",
        validation_alias=AliasChoices("name", "model"),
    )
    url: str = Field(min_length=1, max_length=2048)
    route: Identifier = "chat"
    api_key_env: EnvName | None = None
    timeout_ms: Millis | None = None
    retries: Retries | None = None
    input_usd_per_million: float | None = Field(default=None, ge=0, le=10_000_000)
    output_usd_per_million: float | None = Field(default=None, ge=0, le=10_000_000)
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
        if (self.input_usd_per_million is None) != (self.output_usd_per_million is None):
            raise ValueError("specify both per-million prices or neither")
        if self.api_key_env:
            self._key = secret(self.api_key_env)
        return self

    def headers(self) -> dict[str, str]:
        if self._key is None:
            return {}
        return {"Authorization": "Bearer " + self._key.get_secret_value()}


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
    models: list[Model] = Field(min_length=1, max_length=128)
    policy: Policy = Field(default_factory=Policy)
    services: list[Service] = Field(default_factory=list, max_length=128)
    labels: dict[Identifier, list[str]] = Field(default_factory=dict)
    revision: Identifier = "v1"
    log_requests: bool = False

    def groups(self) -> dict[str, list[Model]]:
        routes = defaultdict(list)
        for model in self.models:
            routes[model.route].append(model)
        return dict(routes)

    @model_validator(mode="after")
    def validate_routes(self) -> Self:
        groups = self.groups()
        for targets in groups.values():
            if len(targets) > 8:
                raise ValueError("at most eight models per route")
            if len({(m.url, m.name) for m in targets}) != len(targets):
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
        return parse_config(src.read(131_073))

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit


PROTOCOLS = {"anthropic", "openai_responses", "openai_chat_completions"}
TRANSPORTS = {
    "anthropic": "langchain_anthropic_unwired",
    "openai_responses": "langchain_openai_responses",
    "openai_chat_completions": "langchain_openai_chat_completions",
}
MODEL_FIELDS = {"kind", "tier", "capabilities"}
AGENT_FIELDS = {"model", "reasoning_effort", "required_capabilities"}
REASONING_EFFORTS = {"low", "medium", "high", "max"}
PROVIDER_FIELDS = {
    "protocol", "base_url", "api_key", "models", "store", "supports_reasoning_effort"
}
MCP_ENV_FIELDS = {
    "aminer": {
        "api_key": ("PATENT_MCP_AMINER_API_KEY", "AMINER_API_KEY", "AMINER_TOKEN")
    },
    "anna": {
        "secret_key": ("PATENT_MCP_ANNAS_SECRET_KEY", "ANNAS_SECRET_KEY"),
        "download_path": ("PATENT_MCP_ANNAS_DOWNLOAD_PATH", "ANNAS_DOWNLOAD_PATH"),
        "base_url": ("PATENT_MCP_ANNAS_BASE_URL", "ANNAS_BASE_URL"),
    },
}
MCP_CHILD_ENV = {
    "aminer": {"api_key": "AMINER_API_KEY"},
    "anna": {
        "secret_key": "ANNAS_SECRET_KEY",
        "download_path": "ANNAS_DOWNLOAD_PATH",
        "base_url": "ANNAS_BASE_URL",
    },
}
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class RuntimeCandidate:
    provider: str
    protocol: str
    model_alias: str
    model: str | None
    kind: str
    tier: str
    reasoning_effort_requested: str
    reasoning_effort_applied: str | None
    effort_mode: str
    capabilities: tuple[str, ...]
    transport: str
    base_url: str
    api_key: str
    store: bool | None
    supports_reasoning_effort: bool
    compatibility_error: str | None
    config_sha256: str | None = None

    def __repr__(self) -> str:
        return (
            f"RuntimeCandidate(provider={self.provider!r}, protocol={self.protocol!r}, "
            f"model={self.model!r}, compatibility_error={self.compatibility_error!r})"
        )


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as file:
            value = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        raise ConfigError(f"cannot load configuration file: {path}") from None
    if not isinstance(value, dict):
        raise ConfigError(f"configuration file must contain a TOML document: {path}")
    return value


def load_mcp_environment(
    name: str,
    secrets_path: Path = Path("config/secrets.local.toml"),
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    fields = MCP_ENV_FIELDS.get(name)
    if fields is None:
        raise ConfigError(f"unsupported MCP: {name}")
    document = _read(secrets_path)
    mcp = document.get("mcp")
    section = mcp.get(name) if isinstance(mcp, dict) else None
    if not isinstance(section, dict):
        raise ConfigError(f"mcp.{name} section is missing")
    unknown = sorted(set(section) - set(fields))
    if unknown:
        raise ConfigError(
            f"mcp.{name} has unsupported fields: {', '.join(unknown)}"
        )
    environment = os.environ if environ is None else environ
    values: dict[str, str] = {}
    errors: list[str] = []
    for field, override_names in fields.items():
        value = next(
            (environment[override] for override in override_names if override in environment),
            section.get(field),
        )
        if field == "base_url" and (value is None or value == ""):
            continue
        valid = isinstance(value, str) and bool(value) and value == value.strip()
        if valid and (field == "api_key" or field == "secret_key"):
            valid = not any(character.isspace() for character in value)
        elif valid and field == "download_path":
            valid = Path(value).is_absolute()
        if not valid:
            errors.append(f"mcp.{name}.{field} is missing or malformed")
            continue
        values[MCP_CHILD_ENV[name][field]] = value
    if errors:
        raise ConfigError("; ".join(errors))
    return values


def _string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item for item in value)
        and len(value) == len(set(value))
    )


def _env_prefix(provider: str) -> str:
    return "PATENT_" + re.sub(r"[^A-Za-z0-9]", "_", provider).upper()


def _override(
    environment: Mapping[str, str], provider: str, field: str, current: object
) -> object:
    name = f"{_env_prefix(provider)}_{field.upper()}"
    return environment[name] if name in environment else current


def _valid_url(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.netloc)
        and bool(parsed.hostname)
        and not any(character.isspace() for character in parsed.netloc)
        and parsed.username is None
        and parsed.password is None
        and (port is None or 0 < port < 65536)
        and not parsed.query
        and not parsed.fragment
    )


def _base_url_sha256(value: str) -> str:
    parsed = urlsplit(value)
    normalized = parsed._replace(
        netloc=parsed.netloc.lower(), path=parsed.path.rstrip("/")
    ).geturl()
    return hashlib.sha256(normalized.encode()).hexdigest()


def _load_validated(
    agents_path: Path,
    routing_path: Path,
    secrets_path: Path,
    *,
    environ: Mapping[str, str] | None,
) -> tuple[dict, dict, dict[str, dict]]:
    agents_document = _read(agents_path)
    routing_document = _read(routing_path)
    secrets_document = _read(secrets_path)
    agents = agents_document.get("agents")
    models = routing_document.get("models")
    provider_priority = routing_document.get("provider_priority")
    provider_values = secrets_document.get("providers")
    errors: list[str] = []
    for label, document, allowed in (
        ("agents", agents_document, {"agents"}),
        ("routing", routing_document, {"provider_priority", "models"}),
        ("secrets", secrets_document, {"providers", "mcp"}),
    ):
        unknown = sorted(set(document) - allowed)
        if unknown:
            errors.append(f"{label} has unsupported top-level fields: {', '.join(unknown)}")
    if not isinstance(agents, dict) or not agents:
        errors.append("agents must be a non-empty table")
        agents = {}
    if not isinstance(models, dict) or not models:
        errors.append("models must be a non-empty table")
        models = {}
    if not _string_list(provider_priority):
        errors.append("provider_priority must contain unique provider names")
        provider_priority = []
    if not isinstance(provider_values, dict) or not provider_values:
        errors.append("providers must be a non-empty table")
        provider_values = {}

    for name, model in models.items():
        if not NAME.fullmatch(name) or not isinstance(model, dict):
            errors.append(f"model {name} must be a named table")
            continue
        unknown = sorted(set(model) - MODEL_FIELDS)
        if unknown:
            errors.append(f"model {name} has unsupported fields: {', '.join(unknown)}")
        for field in ("kind", "tier"):
            if not isinstance(model.get(field), str) or not model[field]:
                errors.append(f"model {name}.{field} must be a non-empty string")
        if not _string_list(model.get("capabilities")):
            errors.append(f"model {name}.capabilities must be unique non-empty strings")

    environment = os.environ if environ is None else environ
    providers: dict[str, dict] = {}
    for name, provider in provider_values.items():
        if not NAME.fullmatch(name) or not isinstance(provider, dict):
            errors.append(f"provider {name} must be a named table")
            continue
        unknown = sorted(set(provider) - PROVIDER_FIELDS)
        if unknown:
            errors.append(f"provider {name} has unsupported fields: {', '.join(unknown)}")
        protocol = provider.get("protocol")
        base_url = _override(environment, name, "base_url", provider.get("base_url"))
        api_key = _override(environment, name, "api_key", provider.get("api_key"))
        provider_models = provider.get("models")
        if protocol not in PROTOCOLS:
            errors.append(f"provider {name}.protocol is unsupported")
        if not _valid_url(base_url):
            errors.append(f"provider {name}.base_url is missing or malformed")
        if (
            not isinstance(api_key, str)
            or not api_key
            or api_key != api_key.strip()
            or any(character.isspace() for character in api_key)
        ):
            errors.append(f"provider {name}.api_key is missing or malformed")
        if not isinstance(provider_models, dict) or not provider_models:
            errors.append(f"provider {name}.models must be a non-empty table")
            provider_models = {}
        resolved_models = {
            alias: _override(environment, name, f"model_{alias}", value)
            for alias, value in provider_models.items()
        }
        for alias, value in resolved_models.items():
            if (
                not NAME.fullmatch(alias)
                or not isinstance(value, str)
                or not value
                or value != value.strip()
            ):
                errors.append(f"provider {name}.models.{alias} is missing or malformed")
            elif alias not in models:
                errors.append(f"provider {name}.models references unknown model {alias}")
        if protocol == "openai_responses" and provider.get("store") is not False:
            errors.append(f"provider {name}.store must be false for OpenAI Responses")
        if protocol != "openai_responses" and "store" in provider:
            errors.append(f"provider {name}.store is only valid for OpenAI Responses")
        supports_reasoning = provider.get("supports_reasoning_effort", False)
        if not isinstance(supports_reasoning, bool):
            errors.append(f"provider {name}.supports_reasoning_effort must be boolean")
            supports_reasoning = False
        providers[name] = {
            "protocol": protocol,
            "base_url": base_url,
            "api_key": api_key,
            "models": resolved_models,
            "store": provider.get("store"),
            "supports_reasoning_effort": supports_reasoning,
        }

    for name, agent in agents.items():
        if not NAME.fullmatch(name) or not isinstance(agent, dict):
            errors.append(f"agent {name} must be a named table")
            continue
        unknown = sorted(set(agent) - AGENT_FIELDS)
        if unknown:
            errors.append(f"agent {name} has unsupported fields: {', '.join(unknown)}")
        model_alias = agent.get("model")
        effort = agent.get("reasoning_effort")
        required_capabilities = agent.get("required_capabilities")
        if not isinstance(model_alias, str) or model_alias not in models:
            errors.append(f"agent {name} references unknown model {model_alias}")
        elif effort not in REASONING_EFFORTS:
            errors.append(f"agent {name}.reasoning_effort is unsupported")
        if not _string_list(required_capabilities):
            errors.append(
                f"agent {name}.required_capabilities must be unique non-empty strings"
            )
        elif (
            isinstance(model_alias, str)
            and isinstance(models.get(model_alias), dict)
            and _string_list(models[model_alias].get("capabilities"))
        ):
            missing = sorted(
                set(required_capabilities) - set(models[model_alias]["capabilities"])
            )
            if missing:
                errors.append(
                    f"agent {name} model {model_alias} lacks required capabilities: "
                    f"{', '.join(missing)}"
                )

    for provider_name in provider_priority:
        provider = providers.get(provider_name)
        if provider is None:
            errors.append(f"provider_priority references unknown provider {provider_name}")
            continue

    if errors:
        raise ConfigError("; ".join(errors))
    return agents_document, routing_document, providers


def validate_config(
    agents_path: Path,
    routing_path: Path,
    secrets_path: Path = Path("config/secrets.local.toml"),
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict, dict]:
    agents, routing, _ = _load_validated(
        agents_path, routing_path, secrets_path, environ=environ
    )
    return agents, routing


def _runtime_candidates(
    agent_name: str,
    agents_document: dict,
    routing_document: dict,
    providers: dict[str, dict],
) -> list[RuntimeCandidate]:
    agent = agents_document["agents"].get(agent_name)
    if not isinstance(agent, dict):
        raise ConfigError(f"unknown agent: {agent_name}")
    model_alias = agent["model"]
    catalog = routing_document["models"][model_alias]
    return [
        RuntimeCandidate(
            provider=provider_name,
            protocol=providers[provider_name]["protocol"],
            model_alias=model_alias,
            model=providers[provider_name]["models"].get(model_alias),
            kind=catalog["kind"],
            tier=catalog["tier"],
            reasoning_effort_requested=agent["reasoning_effort"],
            reasoning_effort_applied=(
                agent["reasoning_effort"]
                if providers[provider_name]["supports_reasoning_effort"]
                and providers[provider_name]["protocol"] in {
                    "openai_responses", "openai_chat_completions"
                }
                and agent["reasoning_effort"] in {"low", "medium", "high"}
                else None
            ),
            effort_mode=(
                "api_parameter"
                if providers[provider_name]["supports_reasoning_effort"]
                and providers[provider_name]["protocol"] in {
                    "openai_responses", "openai_chat_completions"
                }
                and agent["reasoning_effort"] in {"low", "medium", "high"}
                else "model_tier_only"
            ),
            capabilities=tuple(catalog["capabilities"]),
            transport=TRANSPORTS[providers[provider_name]["protocol"]],
            base_url=providers[provider_name]["base_url"],
            api_key=providers[provider_name]["api_key"],
            store=providers[provider_name]["store"],
            supports_reasoning_effort=providers[provider_name]["supports_reasoning_effort"],
            compatibility_error=(
                "model_alias_unavailable"
                if model_alias not in providers[provider_name]["models"]
                else "adapter_unwired"
                if providers[provider_name]["protocol"] == "anthropic"
                else None
            ),
        )
        for provider_name in routing_document["provider_priority"]
    ]


def load_runtime_candidates(
    agent_name: str,
    agents_path: Path,
    routing_path: Path,
    secrets_path: Path = Path("config/secrets.local.toml"),
    *,
    environ: Mapping[str, str] | None = None,
) -> list[RuntimeCandidate]:
    documents = _load_validated(
        agents_path, routing_path, secrets_path, environ=environ
    )
    snapshots, runtime = _runtime_config(*documents)
    if agent_name not in snapshots:
        raise ConfigError(f"unknown agent: {agent_name}")
    return runtime[agent_name]


def load_route_snapshots(
    agents_path: Path,
    routing_path: Path,
    secrets_path: Path = Path("config/secrets.local.toml"),
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, dict]:
    agents_document, routing_document, providers = _load_validated(
        agents_path, routing_path, secrets_path, environ=environ
    )
    return _route_snapshots(agents_document, routing_document, providers)


def _route_snapshots(
    agents_document: dict,
    routing_document: dict,
    providers: dict[str, dict],
) -> dict[str, dict]:
    snapshots = {}
    for agent_name, agent in agents_document["agents"].items():
        runtime = _runtime_candidates(
            agent_name, agents_document, routing_document, providers
        )
        candidates = [
            {
                "provider": candidate.provider,
                "protocol": candidate.protocol,
                "model_alias": candidate.model_alias,
                "model": candidate.model,
                "kind": candidate.kind,
                "tier": candidate.tier,
                "reasoning_effort_requested": candidate.reasoning_effort_requested,
                "reasoning_effort_applied": candidate.reasoning_effort_applied,
                "effort_mode": candidate.effort_mode,
                "capabilities": list(candidate.capabilities),
                "transport": candidate.transport,
                "compatibility_error": candidate.compatibility_error,
            }
            for candidate in runtime
        ]
        frozen = {
            "agent": agent,
            "model": routing_document["models"][runtime[0].model_alias],
            "provider_priority": routing_document["provider_priority"],
            "candidates": [
                {
                    **candidate,
                    "base_url_sha256": _base_url_sha256(private.base_url),
                    "supports_reasoning_effort": private.supports_reasoning_effort,
                    "store": private.store,
                }
                for candidate, private in zip(candidates, runtime, strict=True)
            ],
        }
        primary = candidates[0]
        snapshot = {
            "agent": agent_name,
            "model_alias": primary["model_alias"],
            "reasoning_effort_requested": primary["reasoning_effort_requested"],
            "configured_provider_priority": list(routing_document["provider_priority"]),
            "candidates": candidates,
            "primary_provider": primary["provider"],
            "primary_protocol": primary["protocol"],
            "primary_model": primary["model"] or primary["model_alias"],
            "config_sha256": hashlib.sha256(
                json.dumps(frozen, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        }
        if len(candidates) > 1:
            fallback = candidates[1]
            snapshot.update(
                fallback_provider=fallback["provider"],
                fallback_protocol=fallback["protocol"],
                fallback_model=fallback["model"] or fallback["model_alias"],
            )
        snapshots[agent_name] = snapshot
    return snapshots


def load_runtime_config(
    agents_path: Path,
    routing_path: Path,
    secrets_path: Path = Path("config/secrets.local.toml"),
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, dict], dict[str, list[RuntimeCandidate]]]:
    return _runtime_config(*_load_validated(
        agents_path, routing_path, secrets_path, environ=environ
    ))


def _runtime_config(
    agents_document: dict,
    routing_document: dict,
    providers: dict[str, dict],
) -> tuple[dict[str, dict], dict[str, list[RuntimeCandidate]]]:
    snapshots = _route_snapshots(agents_document, routing_document, providers)
    runtime = {
        agent_name: [
            replace(candidate, config_sha256=snapshots[agent_name]["config_sha256"])
            for candidate in _runtime_candidates(
                agent_name, agents_document, routing_document, providers
            )
        ]
        for agent_name in agents_document["agents"]
    }
    return snapshots, runtime

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Mapping


PROTOCOLS = {"anthropic", "openai_responses", "openai_chat_completions"}
SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
MODEL_FIELDS = {"provider", "protocol", "model", "base_url", "secret_env", "capabilities", "store"}


class ConfigError(ValueError):
    pass


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot load {path}: {error}") from error


def _string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item for item in value)
        and len(value) == len(set(value))
    )


def validate_config(
    agents_path: Path,
    routing_path: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict, dict]:
    agents_document = _read(agents_path)
    routing_document = _read(routing_path)
    agents = agents_document.get("agents")
    routes = routing_document.get("routes")
    models = routing_document.get("models")
    errors: list[str] = []
    if not isinstance(agents, dict) or not agents:
        errors.append("agents must be a non-empty table")
        agents = {}
    if not isinstance(routes, dict) or not routes:
        errors.append("routes must be a non-empty table")
        routes = {}
    if not isinstance(models, dict) or not models:
        errors.append("models must be a non-empty table")
        models = {}

    environment = os.environ if environ is None else environ
    for name, model in models.items():
        if not isinstance(model, dict):
            errors.append(f"model {name} must be a table")
            continue
        unknown = sorted(set(model) - MODEL_FIELDS)
        if unknown:
            errors.append(f"model {name} has unsupported fields: {', '.join(unknown)}")
        for field in ("provider", "protocol", "model", "secret_env"):
            if not isinstance(model.get(field), str) or not model[field]:
                errors.append(f"model {name}.{field} must be a non-empty string")
        protocol = model.get("protocol")
        if protocol not in PROTOCOLS:
            errors.append(f"model {name}.protocol is unsupported: {protocol}")
        capabilities = model.get("capabilities")
        if not _string_list(capabilities):
            errors.append(f"model {name}.capabilities must be unique non-empty strings")
        secret_env = model.get("secret_env")
        if isinstance(secret_env, str) and not SECRET_NAME.fullmatch(secret_env):
            errors.append(f"model {name}.secret_env must be an environment variable name")
        elif isinstance(secret_env, str) and not environment.get(secret_env):
            errors.append(f"environment variable {secret_env} is not set")
        if any(key.lower() in {"api_key", "secret", "token", "password"} for key in model):
            errors.append(f"model {name} contains a secret value; use secret_env")
        if protocol == "openai_responses" and model.get("store") is not False:
            errors.append(f"model {name}.store must be false for OpenAI Responses")

    for name, agent in agents.items():
        if not isinstance(agent, dict):
            errors.append(f"agent {name} must be a table")
            continue
        unknown = sorted(set(agent) - {"route", "required_capabilities"})
        if unknown:
            errors.append(f"agent {name} has unsupported fields: {', '.join(unknown)}")
        route_name = agent.get("route")
        required = agent.get("required_capabilities")
        if not _string_list(required):
            errors.append(f"agent {name}.required_capabilities must be unique non-empty strings")
            required = []
        route = routes.get(route_name) if isinstance(route_name, str) else None
        if not isinstance(route_name, str) or not isinstance(route, dict):
            errors.append(f"agent {name} references unknown route {route_name}")
            continue
        unknown = sorted(set(route) - {"primary", "fallback"})
        if unknown:
            errors.append(f"route {route_name} has unsupported fields: {', '.join(unknown)}")
        for slot in ("primary", "fallback"):
            model_name = route.get(slot)
            if slot == "fallback" and model_name is None:
                continue
            model = models.get(model_name) if isinstance(model_name, str) else None
            if not isinstance(model_name, str) or not isinstance(model, dict):
                errors.append(f"route {route_name}.{slot} references unknown model {model_name}")
                continue
            available = model.get("capabilities")
            missing = sorted(set(required) - set(available if _string_list(available) else []))
            if missing:
                errors.append(
                    f"route {route_name}.{slot} lacks capabilities: {', '.join(missing)}"
                )

    if errors:
        raise ConfigError("; ".join(errors))
    return agents_document, routing_document


def load_route_snapshots(
    agents_path: Path,
    routing_path: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, dict]:
    agents_document, routing_document = validate_config(
        agents_path, routing_path, environ=environ
    )
    snapshots = {}
    for agent_name, agent in agents_document["agents"].items():
        route = routing_document["routes"][agent["route"]]
        primary = routing_document["models"][route["primary"]]
        fallback = (
            routing_document["models"][route["fallback"]]
            if route.get("fallback") is not None
            else None
        )
        frozen = {
            "agent": agent,
            "route": route,
            "primary": primary,
            "fallback": fallback,
        }
        snapshot = {
            "primary_provider": primary["provider"],
            "primary_protocol": primary["protocol"],
            "primary_model": primary["model"],
            "config_sha256": hashlib.sha256(
                json.dumps(frozen, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        }
        if fallback is not None:
            snapshot.update(
                fallback_provider=fallback["provider"],
                fallback_protocol=fallback["protocol"],
                fallback_model=fallback["model"],
            )
        snapshots[agent_name] = snapshot
    return snapshots

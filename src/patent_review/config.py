import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit


PROTOCOLS = {"anthropic", "openai_responses", "openai_chat_completions"}
TRANSPORTS = {
    "anthropic": "httpx_anthropic_messages",
    "openai_responses": "langchain_openai_responses",
    "openai_chat_completions": "langchain_openai_chat_completions",
}
PROFILE_PROTOCOLS = {
    "responses": "openai_responses",
    "anthropic": "anthropic",
    "chat": "openai_chat_completions",
}
PROFILE_ALIASES = {
    "responses": "responses",
    "openai_responses": "responses",
    "anthropic": "anthropic",
    "anthropic_messages": "anthropic",
    "messages": "anthropic",
    "chat": "chat",
    "chat_completions": "chat",
    "openai_chat_completions": "chat",
}
DEFAULT_API_PROFILE_PRIORITY = ("responses", "anthropic", "chat")
_SENSITIVE_REQUEST_OPTION_KEYS = frozenset({
    "api_key", "apikey", "x_api_key",
    "authorization", "token", "api_token", "auth_token", "access_token",
    "secret", "secret_key", "client_secret",
    "password", "passwd", "credential", "credentials",
    "base_url",
})
MODEL_FIELDS = {"kind", "tier", "capabilities"}
AGENT_FIELDS = {"model", "reasoning_effort", "required_capabilities", "candidates"}
CANDIDATE_FIELDS = {
    "provider", "api_profile", "model", "kind", "tier",
    "reasoning_effort", "capabilities", "request_options",
}
REASONING_EFFORTS = {"low", "medium", "high", "max"}
PROVIDER_FIELDS = {
    "protocol", "base_url", "api_key", "models", "store", "supports_reasoning_effort",
    "request_options", "profiles",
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
    "paddleocr": {
        "access_token": (
            "PATENT_MCP_PADDLEOCR_ACCESS_TOKEN",
            "PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN",
            "PADDLEOCR_ACCESS_TOKEN",
        ),
    },
    "patsnap": {
        "api_key": ("PATENT_MCP_PATSNAP_API_KEY", "PATSNAP_API_KEY"),
    },
}
MCP_CHILD_ENV = {
    "aminer": {"api_key": "AMINER_API_KEY"},
    "anna": {
        "secret_key": "ANNAS_SECRET_KEY",
        "download_path": "ANNAS_DOWNLOAD_PATH",
        "base_url": "ANNAS_BASE_URL",
    },
    "paddleocr": {"access_token": "PADDLEOCR_ACCESS_TOKEN"},
    "patsnap": {"api_key": "PATSNAP_API_KEY"},
}
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
MODEL_NAME = re.compile(r"^[^\s]{1,255}$")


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
    api_profile: str = ""
    request_options: Mapping[str, object] = field(default_factory=dict)
    configured_model: str | None = None

    def __repr__(self) -> str:
        return (
            f"RuntimeCandidate(provider={self.provider!r}, api_profile={self.api_profile!r}, "
            f"protocol={self.protocol!r}, model={self.model!r}, "
            f"compatibility_error={self.compatibility_error!r})"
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
        raise ConfigError(f"mcp.{name} has unsupported fields: {', '.join(unknown)}")
    environment = os.environ if environ is None else environ
    values: dict[str, str] = {}
    errors: list[str] = []
    for field_name, override_names in fields.items():
        value = next(
            (environment[override] for override in override_names if override in environment),
            section.get(field_name),
        )
        if field_name == "base_url" and (value is None or value == ""):
            continue
        valid = isinstance(value, str) and bool(value) and value == value.strip()
        if valid and field_name in {"api_key", "secret_key", "access_token"}:
            valid = not any(character.isspace() for character in value)
        elif valid and field_name == "download_path":
            valid = Path(value).is_absolute()
        if not valid:
            errors.append(f"mcp.{name}.{field_name} is missing or malformed")
            continue
        values[MCP_CHILD_ENV[name][field_name]] = value
    if errors:
        raise ConfigError("; ".join(errors))
    return values


def load_mcp_source_root(
    secrets_path: Path = Path("config/secrets.local.toml"),
) -> Path:
    document = _read(secrets_path)
    mcp = document.get("mcp")
    value = mcp.get("source_root") if isinstance(mcp, dict) else None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigError("mcp.source_root is missing or malformed")
    path = Path(value)
    if not path.is_absolute():
        raise ConfigError("mcp.source_root must be an absolute path")
    try:
        path = path.resolve(strict=True)
    except OSError:
        raise ConfigError("mcp.source_root is unavailable") from None
    if not path.is_dir() or path in {Path(path.anchor), Path.home().resolve()}:
        raise ConfigError("mcp.source_root is unavailable")
    return path


def _string_list(value: object, *, allow_empty: bool = False) -> bool:
    return (
        isinstance(value, list)
        and (allow_empty or bool(value))
        and all(isinstance(item, str) and item for item in value)
        and len(value) == len(set(value))
    )


def _env_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", value).upper()


def _env_prefix(provider: str) -> str:
    return "PATENT_" + _env_slug(provider)


def _override(
    environment: Mapping[str, str], provider: str, field_name: str, current: object,
    *, profile: str | None = None,
) -> object:
    names = []
    if profile is not None:
        names.append(f"{_env_prefix(provider)}_{_env_slug(profile)}_{field_name.upper()}")
    names.append(f"{_env_prefix(provider)}_{field_name.upper()}")
    for name in names:
        if name in environment:
            return environment[name]
    return current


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


def _canonical_profile(value: object, protocol: object = None) -> str | None:
    if isinstance(value, str):
        profile = PROFILE_ALIASES.get(value.strip().lower())
        if profile is not None:
            return profile
    if isinstance(protocol, str):
        for profile, candidate_protocol in PROFILE_PROTOCOLS.items():
            if protocol == candidate_protocol:
                return profile
    return None


def _is_sensitive_request_option_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    return normalized in _SENSITIVE_REQUEST_OPTION_KEYS


def _json_object(value: object, field_name: str) -> dict:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ConfigError(f"{field_name} must be a TOML table")
    try:
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        raise ConfigError(f"{field_name} must contain JSON-compatible values") from None
    def has_forbidden_key(item: object) -> bool:
        if isinstance(item, dict):
            for key, nested in item.items():
                if _is_sensitive_request_option_key(key):
                    return True
                if has_forbidden_key(nested):
                    return True
        elif isinstance(item, list):
            return any(has_forbidden_key(nested) for nested in item)
        return False

    if has_forbidden_key(value):
        raise ConfigError(f"{field_name} cannot contain credentials or endpoints")
    return dict(value)


def _profile_specs(
    provider: dict,
    provider_name: str,
    errors: list[str],
    environment: Mapping[str, str],
) -> dict[str, dict]:
    if "profiles" in provider:
        profiles_value = provider.get("profiles")
        if not isinstance(profiles_value, dict):
            errors.append(f"provider {provider_name}.profiles must be a table")
            return {}
        profile_values = profiles_value
        legacy = False
    else:
        protocol = provider.get("protocol")
        profile_name = _canonical_profile(None, protocol)
        if profile_name is None:
            errors.append(f"provider {provider_name}.protocol is unsupported")
            return {}
        profile_values = {profile_name: provider}
        legacy = True

    profiles: dict[str, dict] = {}
    for raw_name, raw_profile in profile_values.items():
        profile_name = _canonical_profile(raw_name, raw_profile.get("protocol") if isinstance(raw_profile, dict) else None)
        if profile_name is None:
            errors.append(f"provider {provider_name} has unsupported API profile {raw_name}")
            continue
        if profile_name in profiles:
            errors.append(f"provider {provider_name} defines API profile {profile_name} more than once")
            continue
        if not isinstance(raw_profile, dict):
            errors.append(f"provider {provider_name}.{profile_name} must be a table")
            continue
        allowed = {
            "protocol", "base_url", "api_key", "models", "store",
            "supports_reasoning_effort", "request_options",
        }
        unknown = sorted(set(raw_profile) - allowed)
        if unknown:
            errors.append(
                f"provider {provider_name}.{profile_name} has unsupported fields: {', '.join(unknown)}"
            )
        protocol = raw_profile.get("protocol", PROFILE_PROTOCOLS[profile_name])
        if protocol not in PROTOCOLS:
            errors.append(f"provider {provider_name}.{profile_name}.protocol is unsupported")
            continue
        if protocol != PROFILE_PROTOCOLS[profile_name]:
            errors.append(
                f"provider {provider_name}.{profile_name}.profile does not match protocol {protocol}"
            )
            continue
        base_url = _override(
            environment, provider_name, "base_url", raw_profile.get("base_url"), profile=profile_name
        )
        api_key = _override(
            environment, provider_name, "api_key", raw_profile.get("api_key"), profile=profile_name
        )
        disabled = base_url in {None, ""} and api_key in {None, ""}
        if disabled:
            profiles[profile_name] = {
                "protocol": protocol, "base_url": "", "api_key": "", "models": {},
                "models_present": False, "store": raw_profile.get("store"),
                "supports_reasoning_effort": bool(raw_profile.get("supports_reasoning_effort", False)),
                "request_options": {}, "enabled": False,
            }
            continue
        if not _valid_url(base_url):
            errors.append(f"provider {provider_name}.{profile_name}.base_url is missing or malformed")
        if (
            not isinstance(api_key, str)
            or not api_key
            or api_key != api_key.strip()
            or any(character.isspace() for character in api_key)
        ):
            errors.append(f"provider {provider_name}.{profile_name}.api_key is missing or malformed")
        model_values = raw_profile.get("models")
        if model_values is None:
            resolved_models: dict[str, str] = {}
            models_present = False
        elif not isinstance(model_values, dict):
            errors.append(f"provider {provider_name}.{profile_name}.models must be a table")
            resolved_models = {}
            models_present = True
        else:
            resolved_models = {}
            models_present = bool(model_values)
            for alias, value in model_values.items():
                value = _override(
                    environment, provider_name, f"model_{alias}", value, profile=profile_name
                )
                if (
                    not NAME.fullmatch(alias)
                    or not isinstance(value, str)
                    or not value
                    or value != value.strip()
                ):
                    errors.append(
                        f"provider {provider_name}.{profile_name}.models.{alias} is missing or malformed"
                    )
                else:
                    resolved_models[alias] = value
        store = raw_profile.get("store")
        if protocol == "openai_responses":
            if store is None and not legacy:
                store = False
            if store is not False:
                errors.append(f"provider {provider_name}.{profile_name}.store must be false for OpenAI Responses")
        elif "store" in raw_profile:
            errors.append(f"provider {provider_name}.{profile_name}.store is only valid for OpenAI Responses")
        supports_reasoning = raw_profile.get("supports_reasoning_effort", False)
        if not isinstance(supports_reasoning, bool):
            errors.append(f"provider {provider_name}.{profile_name}.supports_reasoning_effort must be boolean")
            supports_reasoning = False
        try:
            request_options = _json_object(
                raw_profile.get("request_options", {}),
                f"provider {provider_name}.{profile_name}.request_options",
            )
        except ConfigError as error:
            errors.append(str(error))
            request_options = {}
        profiles[profile_name] = {
            "protocol": protocol,
            "base_url": base_url,
            "api_key": api_key,
            "models": resolved_models,
            "models_present": models_present,
            "store": store,
            "supports_reasoning_effort": supports_reasoning,
            "request_options": request_options,
            "enabled": _valid_url(base_url) and isinstance(api_key, str) and bool(api_key),
        }
    return profiles


def _candidate_specs(agent: dict) -> list[dict]:
    candidates = agent.get("candidates")
    return [dict(candidate) for candidate in candidates]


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
    models = routing_document.get("models", {})
    provider_priority = routing_document.get("provider_priority")
    profile_priority_value = routing_document.get(
        "api_profile_priority", routing_document.get("api_priority", DEFAULT_API_PROFILE_PRIORITY)
    )
    provider_values = secrets_document.get("providers")
    errors: list[str] = []
    for label, document, allowed in (
        ("agents", agents_document, {"agents"}),
        ("routing", routing_document, {"provider_priority", "api_profile_priority", "api_priority", "models"}),
        ("secrets", secrets_document, {"providers", "mcp"}),
    ):
        unknown = sorted(set(document) - allowed)
        if unknown:
            errors.append(f"{label} has unsupported top-level fields: {', '.join(unknown)}")
    if not isinstance(agents, dict) or not agents:
        errors.append("agents must be a non-empty table")
        agents = {}
    if not isinstance(models, dict):
        errors.append("models must be a table")
        models = {}
    if not _string_list(provider_priority):
        errors.append("provider_priority must contain unique provider names")
        provider_priority = []
    if not _string_list(profile_priority_value):
        errors.append("api_profile_priority must contain unique API profiles")
        profile_priority = DEFAULT_API_PROFILE_PRIORITY
    else:
        profile_priority_values = []
        for value in profile_priority_value:
            canonical = _canonical_profile(value)
            if canonical is None:
                errors.append(f"api_profile_priority contains unsupported profile {value}")
            elif canonical not in profile_priority_values:
                profile_priority_values.append(canonical)
        profile_priority = tuple(profile_priority_values)
        if set(profile_priority) != set(DEFAULT_API_PROFILE_PRIORITY):
            errors.append("api_profile_priority must contain responses, anthropic, and chat")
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
        for field_name in ("kind", "tier"):
            if not isinstance(model.get(field_name), str) or not model[field_name]:
                errors.append(f"model {name}.{field_name} must be a non-empty string")
        if not _string_list(model.get("capabilities")):
            errors.append(f"model {name}.capabilities must be unique non-empty strings")

    old_provider_fields = PROVIDER_FIELDS - {"profiles", "request_options"}
    providers: dict[str, dict] = {}
    for name, provider in provider_values.items():
        if not NAME.fullmatch(name) or not isinstance(provider, dict):
            errors.append(f"provider {name} must be a named table")
            continue
        unknown = sorted(set(provider) - PROVIDER_FIELDS)
        if unknown:
            errors.append(f"provider {name} has unsupported fields: {', '.join(unknown)}")
        # Keep this explicit so a malformed old flat provider still gets the
        # same useful validation error instead of silently becoming an empty profile.
        if "profiles" not in provider and not (set(provider) & old_provider_fields):
            errors.append(f"provider {name} must define an API profile")
        profiles = _profile_specs(
            provider, name, errors,
            os.environ if environ is None else environ,
        )
        providers[name] = {"profiles": profiles}

    for provider_name in provider_priority:
        if provider_name not in providers:
            errors.append(f"provider_priority references unknown provider {provider_name}")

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
        if model_alias is not None and (
            not isinstance(model_alias, str) or model_alias not in models
        ):
            errors.append(f"agent {name} references unknown model {model_alias}")
        if effort is not None and effort not in REASONING_EFFORTS:
            errors.append(f"agent {name}.reasoning_effort is unsupported")
        if not _string_list(required_capabilities):
            errors.append(f"agent {name}.required_capabilities must be unique non-empty strings")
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
        candidates = agent.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            errors.append(f"agent {name}.candidates must be a non-empty ordered list")
            continue
        for position, candidate in enumerate(candidates, 1):
            prefix = f"agent {name}.candidates[{position}]"
            if not isinstance(candidate, dict):
                errors.append(f"{prefix} must be a table")
                continue
            unknown = sorted(set(candidate) - CANDIDATE_FIELDS)
            if unknown:
                errors.append(f"{prefix} has unsupported fields: {', '.join(unknown)}")
            provider = candidate.get("provider")
            if not isinstance(provider, str) or provider not in providers:
                errors.append(f"{prefix}.provider references an unknown provider")
            profile = _canonical_profile(candidate.get("api_profile"))
            if profile is None:
                errors.append(f"{prefix}.api_profile is unsupported")
            model = candidate.get("model")
            if not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
                errors.append(f"{prefix}.model must be a concrete non-empty model name")
            candidate_effort = candidate.get("reasoning_effort")
            if candidate_effort not in REASONING_EFFORTS:
                errors.append(f"{prefix}.reasoning_effort is unsupported")
            capabilities = candidate.get("capabilities")
            if not _string_list(capabilities):
                errors.append(f"{prefix}.capabilities must be unique non-empty strings")
            elif _string_list(required_capabilities) and not set(required_capabilities) <= set(capabilities):
                missing = sorted(set(required_capabilities) - set(capabilities))
                errors.append(f"{prefix} lacks required capabilities: {', '.join(missing)}")
            try:
                _json_object(candidate.get("request_options"), f"{prefix}.request_options")
            except ConfigError as error:
                errors.append(str(error))

        enabled = 0
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            provider = providers.get(candidate.get("provider"))
            profile = _canonical_profile(candidate.get("api_profile"))
            if provider and profile and provider["profiles"].get(profile, {}).get("enabled"):
                enabled += 1
        if enabled == 0:
            errors.append(
                f"agent {name} has no enabled route candidates (API profile is missing or malformed)"
            )

    if errors:
        raise ConfigError("; ".join(errors))
    routing_document = dict(routing_document)
    routing_document["api_profile_priority"] = list(profile_priority)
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
    legacy_model_label = agent.get("model")
    if not isinstance(legacy_model_label, str):
        legacy_model_label = None
    candidates = []
    for spec in _candidate_specs(agent):
        provider_name = spec.get("provider")
        profile_name = _canonical_profile(spec.get("api_profile"))
        provider = providers.get(provider_name)
        profile = provider["profiles"].get(profile_name) if provider and profile_name else None
        if profile is None or not profile.get("enabled"):
            continue
        configured_model = spec["model"]
        model = configured_model
        compatibility_error = None
        protocol = profile["protocol"]
        effort = spec["reasoning_effort"]
        applied = (
            effort
            if profile["supports_reasoning_effort"]
            and protocol in {"openai_responses", "openai_chat_completions"}
            and effort in {"low", "medium", "high"}
            else None
        )
        options = dict(profile["request_options"])
        options.update(spec["request_options"])
        if protocol == "openai_responses" and profile["store"] is False:
            options.setdefault("store", False)
        candidates.append(
            RuntimeCandidate(
                provider=provider_name,
                api_profile=profile_name,
                protocol=protocol,
                # Keep the old public field for persisted rows/explain output;
                # it is a label only and never resolves or changes the model.
                model_alias=legacy_model_label or configured_model,
                model=model,
                configured_model=configured_model,
                kind=spec.get("kind", "chat"),
                tier=spec.get("tier", "configured"),
                reasoning_effort_requested=effort,
                reasoning_effort_applied=applied,
                effort_mode="api_parameter" if applied is not None else "model_tier_only",
                capabilities=tuple(spec["capabilities"]),
                request_options=options,
                transport=TRANSPORTS[protocol],
                base_url=profile["base_url"],
                api_key=profile["api_key"],
                store=profile["store"],
                supports_reasoning_effort=profile["supports_reasoning_effort"],
                compatibility_error=compatibility_error,
            )
        )
    return candidates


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


def _public_candidate(candidate: RuntimeCandidate) -> dict:
    return {
        "provider": candidate.provider,
        "api_profile": candidate.api_profile,
        "protocol": candidate.protocol,
        "model_alias": candidate.model_alias,
        "model": candidate.model,
        "configured_model": candidate.configured_model or candidate.model,
        "kind": candidate.kind,
        "tier": candidate.tier,
        "reasoning_effort_requested": candidate.reasoning_effort_requested,
        "reasoning_effort_applied": candidate.reasoning_effort_applied,
        "effort_mode": candidate.effort_mode,
        "capabilities": list(candidate.capabilities),
        "request_options": dict(candidate.request_options),
        "transport": candidate.transport,
        "compatibility_error": candidate.compatibility_error,
    }


def _route_snapshots(
    agents_document: dict,
    routing_document: dict,
    providers: dict[str, dict],
) -> dict[str, dict]:
    snapshots = {}
    for agent_name, agent in agents_document["agents"].items():
        runtime = _runtime_candidates(agent_name, agents_document, routing_document, providers)
        if not runtime:
            raise ConfigError(f"agent {agent_name} has no enabled route candidates")
        candidates = [_public_candidate(candidate) for candidate in runtime]
        frozen = {
            "agent": agent,
            "provider_priority": list(routing_document["provider_priority"]),
            "api_profile_priority": list(routing_document.get("api_profile_priority", DEFAULT_API_PROFILE_PRIORITY)),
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
            "configured_api_profile_priority": list(routing_document.get("api_profile_priority", DEFAULT_API_PROFILE_PRIORITY)),
            "candidates": candidates,
            "primary_provider": primary["provider"],
            "primary_api_profile": primary["api_profile"],
            "primary_protocol": primary["protocol"],
            "primary_model": primary["model"] or primary["model_alias"],
            "config_sha256": hashlib.sha256(
                json.dumps(frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            ).hexdigest(),
        }
        if len(candidates) > 1:
            fallback = candidates[1]
            snapshot.update(
                fallback_provider=fallback["provider"],
                fallback_api_profile=fallback["api_profile"],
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

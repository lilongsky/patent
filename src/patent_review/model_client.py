from collections.abc import Callable, Mapping
import math
import re
from typing import TypeVar

import anthropic
import httpx
import openai
from langchain_core.language_models import BaseChatModel
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI
from pydantic import Field

from .config import RuntimeCandidate


T = TypeVar("T")


class ModelTechnicalError(RuntimeError):
    def __init__(self, error_class: str, *, retry_after: float | None = None):
        self.error_class = (
            error_class
            if isinstance(error_class, str)
            and re.fullmatch(r"model_[a-z0-9_]{1,127}", error_class)
            else "model_technical_failed"
        )
        self.retry_after = _retry_after_seconds(retry_after)
        super().__init__(self.error_class)


class _RuntimeChatOpenAI(ChatOpenAI):
    required_tool_choice_fallback: str | None = Field(default=None, exclude=True)

    def __repr__(self) -> str:
        return f"ChatOpenAI(model={self.model_name!r}, runtime_config=<redacted>)"

    __str__ = __repr__

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        if (
            (tool_choice is True or tool_choice in ("any", "required"))
            and self.required_tool_choice_fallback is not None
        ):
            tool_choice = self.required_tool_choice_fallback
        return super().bind_tools(tools, tool_choice=tool_choice, **kwargs)


class _RuntimeChatAnthropic(ChatAnthropic):
    def __repr__(self) -> str:
        return f"ChatAnthropic(model={self.model!r}, runtime_config=<redacted>)"

    __str__ = __repr__


_ANTHROPIC_LOCAL_OPTION_KEYS = {
    "model", "model_name", "base_url", "api_key", "anthropic_api_url",
    "anthropic_api_key", "max_retries", "store", "use_responses_api",
    "provider", "api_profile", "protocol", "transport",
    "required_tool_choice_fallback", "headers", "default_headers",
    "anthropic_proxy", "model_kwargs",
}
_ANTHROPIC_REQUEST_OPTION_KEYS = {
    "betas", "effort", "max_tokens", "stop", "temperature", "thinking",
    "timeout", "top_k", "top_p",
}


def _anthropic_options(candidate: RuntimeCandidate) -> dict[str, object]:
    options = {
        "model": candidate.model,
        "base_url": candidate.base_url.rstrip("/").removesuffix("/v1"),
        "api_key": candidate.api_key,
        "max_retries": 0,
    }
    for key, value in candidate.request_options.items():
        if key in _ANTHROPIC_LOCAL_OPTION_KEYS or key not in _ANTHROPIC_REQUEST_OPTION_KEYS:
            raise ModelTechnicalError("model_configuration_failed")
        options[key] = value
    options.setdefault("timeout", 120)
    return options


def _openai_options(candidate: RuntimeCandidate) -> dict[str, object]:
    options = {
        "model": candidate.model,
        "base_url": candidate.base_url,
        "api_key": candidate.api_key,
        "use_responses_api": candidate.protocol == "openai_responses",
    }
    for key, value in candidate.request_options.items():
        if key in {"model", "base_url", "api_key", "use_responses_api", "max_retries"}:
            raise ModelTechnicalError("model_configuration_failed")
        if key == "required_tool_choice_fallback":
            if value != "auto":
                raise ModelTechnicalError("model_configuration_failed")
            options[key] = value
            continue
        options[key] = value
    options.setdefault("timeout", 120)
    options["max_retries"] = 0
    if candidate.protocol == "openai_responses":
        options["store"] = False
        if candidate.request_options.get("store", False) is not False:
            raise ModelTechnicalError("model_configuration_failed")
        if candidate.reasoning_effort_applied is not None:
            options["reasoning"] = {"effort": candidate.reasoning_effort_applied}
    elif candidate.reasoning_effort_applied is not None:
        options["reasoning_effort"] = candidate.reasoning_effort_applied
    return options


def build_model(candidate: RuntimeCandidate, *, constructor=None) -> BaseChatModel:
    if candidate.compatibility_error is not None or candidate.model is None:
        raise ModelTechnicalError("model_configuration_failed")
    if candidate.protocol == "anthropic":
        try:
            return (constructor or _RuntimeChatAnthropic)(**_anthropic_options(candidate))
        except ModelTechnicalError:
            raise
        except Exception:
            raise ModelTechnicalError("model_construction_failed") from None
    if candidate.protocol not in {"openai_responses", "openai_chat_completions"}:
        raise ModelTechnicalError("model_adapter_unavailable")
    try:
        return (constructor or _RuntimeChatOpenAI)(**_openai_options(candidate))
    except ModelTechnicalError:
        raise
    except Exception:
        raise ModelTechnicalError("model_construction_failed") from None


def technical_error_class(error: BaseException) -> str | None:
    if isinstance(error, ModelTechnicalError):
        return error.error_class
    if isinstance(error, (openai.APITimeoutError, anthropic.APITimeoutError, httpx.TimeoutException)):
        return "model_timeout"
    if isinstance(error, (openai.RateLimitError, anthropic.RateLimitError)):
        return "model_rate_limited"
    if isinstance(error, (openai.APIConnectionError, anthropic.APIConnectionError, httpx.TransportError)):
        return "model_connection_failed"
    if isinstance(error, (openai.APIResponseValidationError, anthropic.APIResponseValidationError)):
        return "model_protocol_failed"
    if isinstance(error, (openai.APIStatusError, anthropic.APIStatusError, httpx.HTTPStatusError)):
        status = getattr(error, "status_code", None)
        if status is None and isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
        if status == 429:
            return "model_rate_limited"
        if status in {401, 403}:
            return "model_auth_failed"
        if status is not None and status >= 500:
            return "model_server_failed"
        if status == 408:
            return "model_timeout"
        if status in {400, 422}:
            return (
                "model_protocol_failed"
                if _structured_protocol_incompatibility(error)
                else "model_configuration_failed"
            )
        if status in {404, 409}:
            return "model_configuration_failed"
        return "model_provider_rejected_request"
    if isinstance(error, (openai.APIError, anthropic.APIError)):
        # A bare SDK error has no structured proof of a route-level protocol
        # mismatch; keep business/local failures terminal instead of guessing.
        return "model_configuration_failed"
    return None


def _structured_protocol_incompatibility(error: BaseException) -> bool:
    """Recognize only explicit upstream parameter/protocol incompatibility."""
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        response = getattr(error, "response", None)
        try:
            body = response.json() if response is not None else None
        except (AttributeError, ValueError, TypeError):
            body = None
    detail = body.get("error") if isinstance(body, dict) else None
    if not isinstance(detail, dict):
        return False
    values = [detail.get(key) for key in ("type", "code", "message", "param", "field")]
    text = " ".join(value.lower() for value in values if isinstance(value, str))
    if not text or any(word in text for word in ("schema", "tool", "business")):
        return False
    markers = (
        "unsupported parameter", "unknown parameter", "unrecognized parameter",
        "parameter is not supported", "field is not supported", "unsupported api",
        "api profile is not supported", "not implemented",
    )
    typed = {value.lower() for value in values if isinstance(value, str)}
    return bool(
        typed & {"unsupported_parameter", "parameter_not_supported", "unsupported_api"}
        or any(marker in text for marker in markers)
    )


def _retry_after_seconds(value: object) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def retry_after_seconds(error: BaseException) -> float | None:
    if isinstance(error, ModelTechnicalError):
        return error.retry_after
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(error, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("retry-after")
        if value is None:
            value = headers.get("Retry-After")
    except AttributeError:
        return None
    return _retry_after_seconds(value)


def invoke_model(call: Callable[[], T]) -> T:
    try:
        return call()
    except Exception as error:
        error_class = technical_error_class(error)
        if error_class is None:
            raise
        raise ModelTechnicalError(
            error_class, retry_after=retry_after_seconds(error)
        ) from None

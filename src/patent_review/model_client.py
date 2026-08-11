from collections.abc import Callable
import math
import re
from typing import TypeVar

import httpx
import openai
from langchain_openai import ChatOpenAI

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
    def __repr__(self) -> str:
        return f"ChatOpenAI(model={self.model_name!r}, runtime_config=<redacted>)"

    __str__ = __repr__


def build_model(candidate: RuntimeCandidate, *, constructor=None) -> ChatOpenAI:
    if candidate.compatibility_error is not None or candidate.model is None:
        raise ModelTechnicalError("model_configuration_failed")
    if candidate.protocol not in {"openai_responses", "openai_chat_completions"}:
        raise ModelTechnicalError("model_adapter_unavailable")
    options = {
        "model": candidate.model,
        "base_url": candidate.base_url,
        "api_key": candidate.api_key,
        "use_responses_api": candidate.protocol == "openai_responses",
        "max_retries": 0,
    }
    if candidate.protocol == "openai_responses":
        options["store"] = False
        if candidate.reasoning_effort_applied is not None:
            options["reasoning"] = {"effort": candidate.reasoning_effort_applied}
    elif candidate.reasoning_effort_applied is not None:
        options["reasoning_effort"] = candidate.reasoning_effort_applied
    try:
        return (constructor or _RuntimeChatOpenAI)(**options)
    except Exception:
        raise ModelTechnicalError("model_construction_failed") from None


def technical_error_class(error: BaseException) -> str | None:
    if isinstance(error, ModelTechnicalError):
        return error.error_class
    if isinstance(error, (openai.APITimeoutError, httpx.TimeoutException)):
        return "model_timeout"
    if isinstance(error, openai.RateLimitError):
        return "model_rate_limited"
    if isinstance(error, (openai.APIConnectionError, httpx.TransportError)):
        return "model_connection_failed"
    if isinstance(error, openai.APIResponseValidationError):
        return "model_protocol_failed"
    if isinstance(error, (openai.APIStatusError, httpx.HTTPStatusError)):
        status = getattr(error, "status_code", None)
        if status is None and isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
        if status == 429:
            return "model_rate_limited"
        if status is not None and status >= 500:
            return "model_server_failed"
        if status == 408:
            return "model_timeout"
        if status in {400, 401, 403, 404, 409, 422}:
            return "model_configuration_failed"
        return "model_provider_rejected_request"
    if isinstance(error, openai.APIError):
        return "model_protocol_failed"
    return None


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

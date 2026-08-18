from collections.abc import Callable, Mapping, Sequence
import inspect
import json
import math
import re
from typing import Any, TypeVar

import httpx
import openai
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI
from pydantic import Field, PrivateAttr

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


def _tool_schema(tool: object) -> dict[str, object]:
    name = getattr(tool, "name", None) or getattr(tool, "__name__", None)
    if not isinstance(name, str) or not name:
        raise ModelTechnicalError("model_construction_failed")
    description = getattr(tool, "description", None) or getattr(tool, "__doc__", "") or ""
    schema = getattr(tool, "args_schema", None)
    if isinstance(schema, Mapping):
        input_schema = dict(schema)
    elif schema is not None and hasattr(schema, "model_json_schema"):
        input_schema = schema.model_json_schema()
    else:
        signature = inspect.signature(tool) if callable(tool) else None
        properties = {}
        required = []
        if signature is not None:
            for parameter in signature.parameters.values():
                if parameter.kind in {parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD}:
                    continue
                properties[parameter.name] = {"type": "string"}
                if parameter.default is parameter.empty:
                    required.append(parameter.name)
        input_schema = {"type": "object", "properties": properties, "required": required}
    return {
        "name": name,
        "description": str(description),
        "input_schema": input_schema,
    }


def _message_content(message: BaseMessage) -> object:
    content = message.content
    return content if isinstance(content, (str, list)) else str(content)


def _anthropic_messages(messages: Sequence[BaseMessage]) -> tuple[str | None, list[dict[str, object]]]:
    system: list[object] = []
    payload: list[dict[str, object]] = []
    for message in messages:
        if isinstance(message, SystemMessage):
            system.append(_message_content(message))
            continue
        if isinstance(message, HumanMessage):
            payload.append({"role": "user", "content": _message_content(message)})
            continue
        if isinstance(message, ToolMessage):
            payload.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": str(message.tool_call_id),
                    "content": _message_content(message),
                }],
            })
            continue
        if isinstance(message, AIMessage):
            blocks: list[object] = []
            if message.content:
                blocks.extend(message.content if isinstance(message.content, list) else [message.content])
            for call in message.tool_calls:
                blocks.append({
                    "type": "tool_use",
                    "id": call.get("id", "tool-call"),
                    "name": call["name"],
                    "input": call.get("args", {}),
                })
            payload.append({"role": "assistant", "content": blocks or ""})
            continue
        payload.append({"role": "user", "content": _message_content(message)})
    system_value = "\n\n".join(str(value) for value in system) if system else None
    return system_value, payload


class _AnthropicMessagesModel(BaseChatModel):
    model: str
    base_url: str
    api_key: str = Field(repr=False)
    request_options: dict[str, object] = Field(default_factory=dict, repr=False)
    max_retries: int = Field(default=0, repr=False)
    _client: httpx.Client | None = PrivateAttr(default=None)

    @property
    def _llm_type(self) -> str:
        return "anthropic_messages_runtime"

    @property
    def _identifying_params(self) -> Mapping[str, object]:
        return {"model": self.model, "api_profile": "anthropic"}

    def __repr__(self) -> str:
        return f"AnthropicMessages(model={self.model!r}, runtime_config=<redacted>)"

    __str__ = __repr__

    def bind_tools(self, tools: Sequence[object], **kwargs: object):
        serialized = [_tool_schema(tool) for tool in tools]
        return self.bind(tools=serialized, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        del run_manager
        options = dict(self.request_options)
        options.update({key: value for key, value in kwargs.items() if key not in {"stop"}})
        if any(
            key in options
            for key in {"model", "base_url", "api_key", "use_responses_api", "provider", "api_profile", "protocol", "transport"}
        ):
            raise ModelTechnicalError("model_configuration_failed")
        timeout = options.pop("timeout", 120)
        options.pop("max_retries", None)
        options.pop("store", None)
        system, payload_messages = _anthropic_messages(messages)
        request: dict[str, object] = {
            "model": self.model,
            "max_tokens": options.pop("max_tokens", 4096),
            "messages": payload_messages,
        }
        if system is not None:
            request["system"] = system
        if stop is not None:
            request["stop_sequences"] = list(stop) if isinstance(stop, (list, tuple)) else [stop]
        tool_choice = options.pop("tool_choice", None)
        if isinstance(tool_choice, str):
            tool_choice = (
                {"type": tool_choice}
                if tool_choice in {"auto", "any", "none"}
                else {"type": "tool", "name": tool_choice}
            )
        if tool_choice is not None:
            request["tool_choice"] = tool_choice
        for key in ("temperature", "top_p", "top_k", "thinking", "tools", "metadata"):
            if key in options:
                request[key] = options.pop(key)
        if options:
            request.update(options)
        endpoint = self.base_url.rstrip("/")
        if not endpoint.endswith("/messages"):
            endpoint += "/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        try:
            response = httpx.post(
                endpoint, headers=headers, json=request,
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
        except json.JSONDecodeError as error:
            raise httpx.ProtocolError("Anthropic response was not JSON") from error
        blocks = data.get("content") if isinstance(data, dict) else None
        if not isinstance(blocks, list):
            raise httpx.ProtocolError("Anthropic response content is invalid")
        tool_calls = [
            {
                "name": block.get("name"),
                "args": block.get("input", {}),
                "id": block.get("id", "tool-call"),
                "type": "tool_call",
            }
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        message = AIMessage(
            content=blocks,
            tool_calls=tool_calls,
            response_metadata={
                key: data[key] for key in ("id", "model", "stop_reason", "usage")
                if isinstance(data, dict) and key in data
            },
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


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
            return _AnthropicMessagesModel(
                model=candidate.model,
                base_url=candidate.base_url,
                api_key=candidate.api_key,
                request_options=dict(candidate.request_options),
                max_retries=0,
            )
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
    if isinstance(error, openai.APIError):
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

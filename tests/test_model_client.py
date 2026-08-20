from dataclasses import replace
from unittest import mock

import httpx
import openai
import anthropic
from langchain_core.tools import StructuredTool
import sys
import traceback
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review.config import RuntimeCandidate  # noqa: E402
from patent_review.model_client import (  # noqa: E402
    ModelTechnicalError,
    build_model,
    invoke_model,
    technical_error_class,
)


def candidate(protocol: str, *, applied: str | None = None) -> RuntimeCandidate:
    return RuntimeCandidate(
        provider="test-provider",
        protocol=protocol,
        model_alias="deepseek_pro",
        model="provider-model",
        kind="chat",
        tier="reasoning",
        reasoning_effort_requested=applied or "max",
        reasoning_effort_applied=applied,
        effort_mode="api_parameter" if applied else "model_tier_only",
        capabilities=("text", "tool_calling", "structured_output"),
        transport=f"langchain_{protocol}",
        base_url="https://private-endpoint.invalid/v1",
        api_key="private-api-key",
        store=False if protocol == "openai_responses" else None,
        supports_reasoning_effort=applied is not None,
        compatibility_error=None,
    )


class ModelClientTest(unittest.TestCase):
    def test_official_adapter_arguments_match_protocol_and_effort_mode(self):
        calls = []

        def constructor(**kwargs):
            calls.append(kwargs)
            return object()

        response = build_model(
            candidate("openai_responses", applied="high"), constructor=constructor
        )
        chat = build_model(
            candidate("openai_chat_completions", applied="medium"),
            constructor=constructor,
        )
        tier_only = build_model(
            candidate("openai_responses"), constructor=constructor
        )

        self.assertIsNot(response, chat)
        self.assertEqual(calls[0]["use_responses_api"], True)
        self.assertIs(calls[0]["store"], False)
        self.assertEqual(calls[0]["reasoning"], {"effort": "high"})
        self.assertNotIn("reasoning_effort", calls[0])
        self.assertTrue(all(call["timeout"] == 120 for call in calls))
        self.assertEqual(calls[1]["use_responses_api"], False)
        self.assertEqual(calls[1]["reasoning_effort"], "medium")
        self.assertNotIn("store", calls[1])
        self.assertNotIn("reasoning", calls[2])
        self.assertNotIn("reasoning_effort", calls[2])
        self.assertTrue(all(call["max_retries"] == 0 for call in calls))

    def test_chat_adapter_can_relax_required_tool_choice_for_thinking_provider(self):
        private = replace(
            candidate("openai_chat_completions"),
            request_options={"required_tool_choice_fallback": "auto"},
        )
        structured_tool = StructuredTool(
            name="result",
            description="Return the result.",
            args_schema={"type": "object", "properties": {}, "required": []},
        )

        bound = build_model(private).bind_tools(
            [structured_tool], tool_choice="required"
        )
        named = build_model(private).bind_tools(
            [structured_tool],
            tool_choice={"type": "function", "function": {"name": "result"}},
        )

        self.assertEqual(bound.kwargs["tool_choice"], "auto")
        self.assertEqual(named.kwargs["tool_choice"]["function"]["name"], "result")

    def test_repr_and_errors_never_render_key_endpoint_or_transport_body(self):
        private = candidate("openai_responses")
        model = build_model(private)
        rendered = repr(model) + str(model) + repr(private)
        self.assertNotIn(private.api_key, rendered)
        self.assertNotIn(private.base_url, rendered)

        def broken_constructor(**kwargs):
            raise RuntimeError(f"{kwargs['api_key']} {kwargs['base_url']}")

        with self.assertRaises(ModelTechnicalError) as construction:
            build_model(private, constructor=broken_constructor)
        rendered = "".join(traceback.format_exception(construction.exception))
        self.assertEqual(construction.exception.error_class, "model_construction_failed")
        self.assertNotIn(private.api_key, rendered)
        self.assertNotIn(private.base_url, rendered)

        request = httpx.Request("POST", private.base_url)

        def disconnected():
            raise httpx.ConnectError(
                f"private response at {private.base_url}: patent body", request=request
            )

        with self.assertRaises(ModelTechnicalError) as invocation:
            invoke_model(disconnected)
        rendered = "".join(traceback.format_exception(invocation.exception))
        self.assertEqual(invocation.exception.error_class, "model_connection_failed")
        self.assertNotIn(private.base_url, rendered)
        self.assertNotIn("patent body", rendered)

    def test_http_400_422_only_fallback_for_structured_protocol_incompatibility(self):
        request = httpx.Request("POST", "https://private-endpoint.invalid/v1")
        unsupported = httpx.Response(
            400,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "message": "Unsupported parameter: temperature",
                    "param": "temperature",
                }
            },
            request=request,
        )
        business = httpx.Response(
            422,
            json={"error": {"type": "invalid_request_error", "message": "schema validation failed"}},
            request=request,
        )
        opaque = httpx.Response(400, content=b"upstream rejected request", request=request)
        self.assertEqual(
            technical_error_class(
                httpx.HTTPStatusError("unsupported", request=request, response=unsupported)
            ),
            "model_protocol_failed",
        )
        self.assertEqual(
            technical_error_class(
                httpx.HTTPStatusError("business", request=request, response=business)
            ),
            "model_configuration_failed",
        )
        self.assertEqual(
            technical_error_class(
                httpx.HTTPStatusError("opaque", request=request, response=opaque)
            ),
            "model_configuration_failed",
        )

    def test_anthropic_constructor_arguments_and_local_options(self):
        private = replace(
            candidate("anthropic"),
            request_options={
                "timeout": 3,
                "temperature": 0.2,
                "max_tokens": 123,
                "top_p": 0.8,
            },
        )
        built = object()
        calls = []

        def constructor(**kwargs):
            calls.append(kwargs)
            return built

        self.assertIs(build_model(private, constructor=constructor), built)
        self.assertEqual(
            calls,
            [{
                "model": private.model,
                "base_url": "https://private-endpoint.invalid",
                "api_key": private.api_key,
                "max_retries": 0,
                "timeout": 3,
                "temperature": 0.2,
                "max_tokens": 123,
                "top_p": 0.8,
            }],
        )

        for key, value in {
            "max_retries": 0,
            "store": False,
            "model": "other-model",
            "base_url": "https://other.invalid",
            "api_key": "other-key",
            "protocol": "anthropic",
            "headers": {"x-test": "value"},
            "unknown_option": True,
        }.items():
            with self.subTest(key=key):
                with self.assertRaises(ModelTechnicalError) as error:
                    build_model(
                        replace(private, request_options={key: value}),
                        constructor=constructor,
                    )
                self.assertEqual(error.exception.error_class, "model_configuration_failed")

        model = build_model(replace(private, request_options={}))
        rendered = repr(model) + str(model)
        self.assertNotIn(private.api_key, rendered)
        self.assertNotIn(private.base_url, rendered)
        tool = StructuredTool(
            name="result",
            description="Return the result.",
            args_schema={
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        )
        bound = model.bind_tools([tool], tool_choice="any")
        self.assertEqual(bound.kwargs["tool_choice"], {"type": "any"})
        self.assertEqual(bound.kwargs["tools"][0]["input_schema"]["required"], ["value"])

    def test_anthropic_sdk_errors_keep_technical_error_classes(self):
        request = httpx.Request("POST", "https://private-endpoint.invalid/v1")
        self.assertEqual(
            technical_error_class(anthropic.APITimeoutError(request)),
            "model_timeout",
        )
        self.assertEqual(
            technical_error_class(anthropic.APIConnectionError(request=request)),
            "model_connection_failed",
        )
        response = httpx.Response(
            429,
            json={"error": {"type": "rate_limit_error"}},
            request=request,
        )
        self.assertEqual(
            technical_error_class(
                anthropic.RateLimitError(
                    "rate limited", response=response, body=response.json()
                )
            ),
            "model_rate_limited",
        )
        self.assertEqual(
            technical_error_class(
                anthropic.APIStatusError(
                    "server failed",
                    response=httpx.Response(500, request=request),
                    body=None,
                )
            ),
            "model_server_failed",
        )

    def test_opaque_sdk_error_is_not_a_switchable_protocol_failure(self):
        error = openai.APIError(
            "opaque provider error",
            httpx.Request("POST", "https://private-endpoint.invalid/v1"),
            body=None,
        )
        self.assertEqual(technical_error_class(error), "model_configuration_failed")


if __name__ == "__main__":
    unittest.main()

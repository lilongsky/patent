import httpx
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
        self.assertEqual(calls[1]["use_responses_api"], False)
        self.assertEqual(calls[1]["reasoning_effort"], "medium")
        self.assertNotIn("store", calls[1])
        self.assertNotIn("reasoning", calls[2])
        self.assertNotIn("reasoning_effort", calls[2])
        self.assertTrue(all(call["max_retries"] == 0 for call in calls))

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


if __name__ == "__main__":
    unittest.main()

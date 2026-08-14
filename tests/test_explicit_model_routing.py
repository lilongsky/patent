import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patent_review.config import ConfigError, load_route_snapshots, load_runtime_config
from patent_review.db import BusinessRuleError, _safe_request_options
from patent_review.model_client import ModelTechnicalError
from patent_review.runner import M2Error, _M3StructuredOutputValidationError, _M3ToolInputValidationError
from patent_review.config import RuntimeCandidate
from patent_review import runner


AGENTS = """
[agents.alpha]
required_capabilities = ["text"]

[[agents.alpha.candidates]]
provider = "shared"
api_profile = "responses"
model = "provider-pro-a"
kind = "chat"
tier = "pro"
reasoning_effort = "high"
capabilities = ["text", "tool_calling"]
request_options = { store = false }

[[agents.alpha.candidates]]
provider = "shared"
api_profile = "anthropic"
model = "provider-pro-anthropic"
kind = "chat"
tier = "pro"
reasoning_effort = "high"
capabilities = ["text", "tool_calling"]
request_options = { timeout = 3, max_tokens = 42 }

[[agents.alpha.candidates]]
provider = "shared"
api_profile = "chat"
model = "provider-pro-b"
kind = "chat"
tier = "pro"
reasoning_effort = "high"
capabilities = ["text", "structured_output"]
request_options = { temperature = 0.1 }

[[agents.alpha.candidates]]
provider = "empty"
api_profile = "responses"
model = "never-used"
kind = "chat"
tier = "pro"
reasoning_effort = "high"
capabilities = ["text"]
request_options = { store = false }

[agents.beta]
required_capabilities = ["text"]

[[agents.beta.candidates]]
provider = "shared"
api_profile = "chat"
model = "provider-flash-b"
kind = "chat"
tier = "flash"
reasoning_effort = "max"
capabilities = ["text", "tool_calling"]
request_options = { top_p = 0.8 }
"""

ROUTING = """
provider_priority = ["shared", "empty"]
api_profile_priority = ["responses", "anthropic", "chat"]
"""

SECRETS = """
[providers.shared.profiles.responses]
protocol = "openai_responses"
base_url = "https://shared.example/v1"
api_key = "shared-responses-key"
store = false

[providers.shared.profiles.chat]
protocol = "openai_chat_completions"
base_url = "https://shared.example/v1"
api_key = "shared-chat-key"

[providers.shared.profiles.anthropic]
protocol = "anthropic"
base_url = "https://shared.example/v1"
api_key = "shared-anthropic-key"

[providers.empty.profiles.responses]
protocol = "openai_responses"
base_url = ""
api_key = ""
store = false
"""


class ExplicitRoutingTest(unittest.TestCase):
    def files(self, *, secrets: str = SECRETS):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        agents = root / "agents.toml"
        routing = root / "routing.toml"
        secret_file = root / "secrets.toml"
        agents.write_text(AGENTS, encoding="utf-8")
        routing.write_text(ROUTING, encoding="utf-8")
        secret_file.write_text(secrets, encoding="utf-8")
        return directory, agents, routing, secret_file

    def test_agent_routes_bind_provider_profile_concrete_model_and_options(self):
        directory, agents, routing, secrets = self.files()
        self.addCleanup(directory.cleanup)
        snapshots, runtime = load_runtime_config(agents, routing, secrets, environ={})

        self.assertEqual(
            [(item.provider, item.api_profile, item.model) for item in runtime["alpha"]],
            [
                ("shared", "responses", "provider-pro-a"),
                ("shared", "anthropic", "provider-pro-anthropic"),
                ("shared", "chat", "provider-pro-b"),
            ],
        )
        self.assertEqual(runtime["beta"][0].model, "provider-flash-b")
        self.assertEqual(runtime["alpha"][0].request_options, {"store": False})
        self.assertEqual(runtime["alpha"][1].request_options, {"timeout": 3, "max_tokens": 42})
        self.assertEqual(snapshots["alpha"]["candidates"][2]["api_profile"], "chat")
        self.assertEqual(snapshots["alpha"]["candidates"][2]["configured_model"], "provider-pro-b")

    def test_empty_profile_is_skipped_and_order_is_preserved(self):
        directory, agents, routing, secrets = self.files()
        self.addCleanup(directory.cleanup)
        snapshots = load_route_snapshots(agents, routing, secrets, environ={})
        self.assertEqual(
            [(item["provider"], item["api_profile"]) for item in snapshots["alpha"]["candidates"]],
            [("shared", "responses"), ("shared", "anthropic"), ("shared", "chat")],
        )
        self.assertEqual(snapshots["alpha"]["configured_api_profile_priority"], [
            "responses", "anthropic", "chat"
        ])

    def test_snapshot_hash_excludes_key_but_binds_endpoint_and_redacts_options(self):
        directory, agents, routing, secrets = self.files()
        self.addCleanup(directory.cleanup)
        first = load_route_snapshots(agents, routing, secrets, environ={})
        rotated = secrets.read_text(encoding="utf-8").replace(
            "shared-responses-key", "rotated-key"
        )
        secrets.write_text(rotated, encoding="utf-8")
        second = load_route_snapshots(agents, routing, secrets, environ={})
        self.assertEqual(first, second)
        changed = rotated.replace("https://shared.example/v1", "https://changed.example/v1")
        secrets.write_text(changed, encoding="utf-8")
        third = load_route_snapshots(agents, routing, secrets, environ={})
        self.assertNotEqual(first["alpha"]["config_sha256"], third["alpha"]["config_sha256"])
        persisted = json.dumps(first, ensure_ascii=False)
        self.assertNotIn("shared-responses-key", persisted)
        self.assertNotIn("https://shared.example/v1", persisted)

    def test_nested_credential_key_in_request_options_is_rejected(self):
        bad_agents = AGENTS.replace(
            'request_options = { temperature = 0.1 }',
            'request_options = { headers = { "x-api-key" = "do-not-store" } }',
        )
        directory, agents, routing, secrets = self.files()
        self.addCleanup(directory.cleanup)
        agents.write_text(bad_agents, encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "credentials or endpoints"):
            load_route_snapshots(agents, routing, secrets, environ={})

    def test_profile_protocol_mismatch_is_rejected(self):
        bad_secrets = SECRETS.replace(
            '[providers.shared.profiles.responses]\nprotocol = "openai_responses"',
            '[providers.shared.profiles.responses]\nprotocol = "anthropic"',
        )
        directory, agents, routing, secrets = self.files(secrets=bad_secrets)
        self.addCleanup(directory.cleanup)
        with self.assertRaisesRegex(ConfigError, "profile does not match protocol"):
            load_route_snapshots(agents, routing, secrets, environ={})

    def test_db_request_options_allow_max_tokens_but_reject_nested_credentials(self):
        self.assertEqual(_safe_request_options({"max_tokens": 42}), {"max_tokens": 42})
        for key in ("x-api-key", "authorization", "access_token", "secret", "password", "credential", "base_url"):
            with self.subTest(key=key), self.assertRaises(BusinessRuleError):
                _safe_request_options({"headers": {key: "private"}})

    def runtime_route(self):
        digest = "a" * 64
        values = (
            ("opencodeGO", "chat", "open-model", "openai_chat_completions"),
            ("volcengine_coding_plan", "responses", "volc-model", "openai_responses"),
            ("packyapi", "responses", "packy-model", "openai_responses"),
        )
        runtime = []
        public = []
        for provider, profile, model, protocol in values:
            item = RuntimeCandidate(
                provider=provider,
                api_profile=profile,
                protocol=protocol,
                model_alias=model,
                model=model,
                configured_model=model,
                kind="chat",
                tier="pro",
                reasoning_effort_requested="high",
                reasoning_effort_applied=None,
                effort_mode="model_tier_only",
                capabilities=("text", "tool_calling"),
                transport="test",
                base_url="https://example.invalid/v1",
                api_key="test-key",
                store=False if protocol == "openai_responses" else None,
                supports_reasoning_effort=False,
                compatibility_error=None,
                config_sha256=digest,
                request_options={"store": False} if protocol == "openai_responses" else {},
            )
            runtime.append(item)
            public.append({
                "provider": provider,
                "api_profile": profile,
                "protocol": protocol,
                "model_alias": model,
                "model": model,
                "configured_model": model,
                "kind": "chat",
                "tier": "pro",
                "reasoning_effort_requested": "high",
                "reasoning_effort_applied": None,
                "effort_mode": "model_tier_only",
                "capabilities": ["text", "tool_calling"],
                "request_options": item.request_options,
                "transport": "test",
                "compatibility_error": None,
            })
        return {
            "config_sha256": digest,
            "candidates": public,
        }, runtime

    def invoke_with_patches(self, route, runtime, error_by_provider):
        built = []
        starts = []
        attempts = []

        def start_attempt(*_args, **kwargs):
            attempt_id = f"attempt_{len(attempts) + 1}"
            attempts.append(attempt_id)
            return attempt_id, "unused"

        def start_model(*_args, **kwargs):
            starts.append(kwargs.get("route_step"))
            return 0.0

        def factory(model, _workspace):
            built.append(model.provider)

            def invoke(_context):
                error = error_by_provider.get(model.provider)
                if error is not None:
                    raise error
                return {"status": "ok"}

            return invoke

        with mock.patch("patent_review.runner._start_attempt", side_effect=start_attempt), \
            mock.patch("patent_review.runner._record_model_start", side_effect=start_model), \
            mock.patch("patent_review.runner._record_model_end"), \
            mock.patch("patent_review.runner._record_model_attempt_failure"), \
            mock.patch("patent_review.runner.terminate_attempt"), \
            mock.patch("patent_review.runner.build_model", side_effect=lambda candidate: candidate):
            result = runner._invoke_candidate_model(
                Path("unused.sqlite"), Path("unused"), "CASE", "task-info", "coordinator",
                route, "b" * 64, {}, fixed_invoke=None, runtime_candidates=runtime,
                factory=factory, sleeper=lambda _seconds: self.fail("retry sleep is forbidden"),
            )
        return result, built, starts, attempts

    def test_auth_failures_try_each_route_once_then_reach_packy(self):
        route, runtime = self.runtime_route()
        result, built, starts, attempts = self.invoke_with_patches(
            route,
            runtime,
            {
                "opencodeGO": ModelTechnicalError("model_auth_failed"),
                "volcengine_coding_plan": ModelTechnicalError("model_auth_failed"),
            },
        )
        self.assertEqual(result[0], {"status": "ok"})
        self.assertEqual(built, ["opencodeGO", "volcengine_coding_plan", "packyapi"])
        self.assertEqual(starts, ["primary", "fallback", "fallback"])
        self.assertEqual(attempts, ["attempt_1", "attempt_2", "attempt_3"])

    def test_configuration_failure_skips_retry_and_uses_next_route(self):
        route, runtime = self.runtime_route()
        result, built, starts, _attempts = self.invoke_with_patches(
            route, runtime, {"opencodeGO": ModelTechnicalError("model_configuration_failed")}
        )
        self.assertEqual(result[0], {"status": "ok"})
        self.assertEqual(built, ["opencodeGO", "volcengine_coding_plan"])
        self.assertEqual(starts, ["primary", "fallback"])

    def test_schema_and_tool_errors_never_switch_provider(self):
        for error in (
            _M3StructuredOutputValidationError("schema invalid"),
            _M3ToolInputValidationError("tool input invalid"),
        ):
            with self.subTest(error=type(error).__name__):
                route, runtime = self.runtime_route()
                with self.assertRaises(M2Error):
                    self.invoke_with_patches(
                        route, runtime, {"opencodeGO": error}
                    )


if __name__ == "__main__":
    unittest.main()

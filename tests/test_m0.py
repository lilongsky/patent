import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.config import (  # noqa: E402
    ConfigError,
    load_mcp_environment,
    load_mcp_source_root,
    load_route_snapshots,
    load_runtime_candidates,
    load_runtime_config,
    validate_config,
)
from patent_review.db import MigrationError, connect, migrate  # noqa: E402
from patent_review.graph import TECHNICAL_FIELDS, run_checkpoint  # noqa: E402
from patent_review.runner import create_case_from_identifier  # noqa: E402


def write_test_secrets(directory: Path, *, effort: bool = False) -> Path:
    source = (ROOT / "config" / "secrets.example.toml").read_text(encoding="utf-8")
    replacements = {
        'base_url = ""': 'base_url = "https://example.invalid/v1"',
        'api_key = ""': 'api_key = "test-only-key"',
        'deepseek_pro = ""': 'deepseek_pro = "test-pro"',
        'deepseek_flash = ""': 'deepseek_flash = "test-flash"',
        'source_root = ""': f'source_root = "{ROOT}"',
    }
    for old, new in replacements.items():
        source = source.replace(old, new)
    if effort:
        source = source.replace(
            "supports_reasoning_effort = false", "supports_reasoning_effort = true"
        )
    path = directory / "secrets.toml"
    path.write_text(source, encoding="utf-8")
    return path


class MigrationTest(unittest.TestCase):
    def copy_migrations(self, root: Path) -> Path:
        migrations = root / "migrations"
        migrations.mkdir()
        shutil.copy(ROOT / "migrations" / "001_core.sql", migrations)
        return migrations

    def test_repeatable_migration_and_checksum_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "workflow.sqlite"
            migrations = self.copy_migrations(root)
            migrate(database, migrations)
            migrate(database, migrations)
            with contextlib.closing(connect(database)) as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM schema_migrations").fetchone()[0],
                    1,
                )
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(connection.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
            migration = migrations / "001_core.sql"
            migration.write_text(migration.read_text(encoding="utf-8") + "\n-- changed\n", encoding="utf-8")
            with self.assertRaisesRegex(MigrationError, "checksum mismatch"):
                migrate(database, migrations)

    def test_newer_database_and_failed_migration_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "workflow.sqlite"
            migrations = self.copy_migrations(root)
            migrate(database, migrations)
            (migrations / "002_broken.sql").write_text(
                "CREATE TABLE must_rollback(value TEXT);\nINSERT INTO missing_table VALUES (1);\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(MigrationError, "002_broken.sql"):
                migrate(database, migrations)
            with contextlib.closing(sqlite3.connect(database)) as connection:
                self.assertIsNone(
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='must_rollback'"
                    ).fetchone()
                )
                (migrations / "002_broken.sql").unlink()
                connection.execute(
                    "INSERT INTO schema_migrations VALUES (999, '999_future.sql', 'x', 'now')"
                )
                connection.commit()
            with self.assertRaisesRegex(MigrationError, "newer than this program"):
                migrate(database, migrations)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.secrets = write_test_secrets(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def test_mcp_secrets_use_toml_then_optional_environment_overrides(self):
        secrets = self.root / "mcp-secrets.toml"
        secrets.write_text(
            f'[mcp]\nsource_root = "{self.root}"\n\n'
            '[mcp.aminer]\napi_key = "toml-aminer"\n\n'
            '[mcp.anna]\nsecret_key = "toml-anna"\n'
            'download_path = "/portable/downloads"\n'
            'base_url = "annas-archive.li"\n\n'
            '[mcp.paddleocr]\naccess_token = "toml-paddle"\n',
            encoding="utf-8",
        )
        self.assertEqual(
            load_mcp_environment("aminer", secrets, environ={}),
            {"AMINER_API_KEY": "toml-aminer"},
        )
        self.assertEqual(load_mcp_source_root(secrets), self.root.resolve())
        relative = self.root / "relative-source.toml"
        relative.write_text('[mcp]\nsource_root = "patent"\n', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "must be an absolute path"):
            load_mcp_source_root(relative)
        self.assertEqual(
            load_mcp_environment(
                "aminer", secrets,
                environ={
                    "AMINER_TOKEN": "native-override",
                    "PATENT_MCP_AMINER_API_KEY": "project-override",
                },
            ),
            {"AMINER_API_KEY": "project-override"},
        )
        self.assertEqual(
            load_mcp_environment(
                "anna", secrets,
                environ={"ANNAS_SECRET_KEY": "env-anna"},
            ),
            {
                "ANNAS_SECRET_KEY": "env-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
                "ANNAS_BASE_URL": "annas-archive.li",
            },
        )
        self.assertEqual(
            load_mcp_environment(
                "anna", secrets,
                environ={
                    "ANNAS_SECRET_KEY": "env-anna",
                    "ANNAS_BASE_URL": "native.example",
                },
            )["ANNAS_BASE_URL"],
            "native.example",
        )
        self.assertEqual(
            load_mcp_environment(
                "anna", secrets,
                environ={
                    "ANNAS_BASE_URL": "native.example",
                    "PATENT_MCP_ANNAS_BASE_URL": "project.example",
                },
            )["ANNAS_BASE_URL"],
            "project.example",
        )
        self.assertEqual(
            load_mcp_environment("paddleocr", secrets, environ={}),
            {"PADDLEOCR_ACCESS_TOKEN": "toml-paddle"},
        )
        empty_base_url = self.root / "mcp-secrets-empty-base-url.toml"
        empty_base_url.write_text(
            secrets.read_text(encoding="utf-8").replace(
                'base_url = "annas-archive.li"', 'base_url = ""'
            ),
            encoding="utf-8",
        )
        self.assertNotIn(
            "ANNAS_BASE_URL",
            load_mcp_environment("anna", empty_base_url, environ={}),
        )
        malformed = self.root / "mcp-secrets-malformed-base-url.toml"
        malformed.write_text(
            secrets.read_text(encoding="utf-8").replace(
                'base_url = "annas-archive.li"',
                'base_url = " annas-archive.li"',
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigError, r"mcp\.anna\.base_url"):
            load_mcp_environment("anna", malformed, environ={})

    def test_unselected_empty_mcp_section_does_not_block_other_mcp(self):
        secrets = self.root / "mcp-secrets.toml"
        secrets.write_text(
            '[mcp.aminer]\napi_key = "toml-aminer"\n\n'
            '[mcp.anna]\nsecret_key = ""\ndownload_path = ""\n',
            encoding="utf-8",
        )
        self.assertEqual(
            load_mcp_environment("aminer", secrets, environ={}),
            {"AMINER_API_KEY": "toml-aminer"},
        )
        with self.assertRaisesRegex(ConfigError, r"mcp\.anna\.secret_key"):
            load_mcp_environment("anna", secrets, environ={})

    def test_latest_mcp_caller_root_is_the_parent_of_workspace(self):
        project = self.root / "project"
        nested = project / "workspace" / "isolated-run"
        nested.mkdir(parents=True)
        self.assertEqual(cli._mcp_caller_root(nested), project.resolve())
        outside = self.root / "cases"
        outside.mkdir()
        with self.assertRaisesRegex(ConfigError, "inside a workspace directory"):
            cli._mcp_caller_root(outside)

    def test_mcp_values_do_not_change_model_route_snapshot(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        first = load_route_snapshots(agents, routing, self.secrets, environ={})
        changed = self.root / "changed-mcp.toml"
        changed.write_text(
            self.secrets.read_text(encoding="utf-8").replace(
                '[mcp.aminer]\napi_key = "test-only-key"',
                '[mcp.aminer]\napi_key = "another-mcp-secret"',
            ),
            encoding="utf-8",
        )
        second = load_route_snapshots(agents, routing, changed, environ={})
        self.assertEqual(first, second)

    def test_global_priority_agent_bindings_and_optional_env_override(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        secrets = self.secrets
        agents_document, _ = validate_config(agents, routing, secrets, environ={})
        snapshots = load_route_snapshots(agents, routing, secrets, environ={})
        bound_snapshots, bound_runtime = load_runtime_config(
            agents, routing, secrets, environ={}
        )
        self.assertEqual(bound_snapshots, snapshots)
        self.assertTrue(all(
            candidate.config_sha256 == snapshots[agent_name]["config_sha256"]
            for agent_name, candidates in bound_runtime.items()
            for candidate in candidates
        ))
        self.assertEqual(set(snapshots), {
            "coordinator", "judge", "feature", "compare", "screen", "search", "paper",
            "pscreen", "report", "fetch", "amendment_review", "reply_review", "reply"
        })
        self.assertEqual(
            {name: (value["model_alias"], value["reasoning_effort_requested"])
            for name, value in snapshots.items()},
            {
                "coordinator": ("deepseek_pro", "high"),
                "judge": ("kimi_k3", "max"),
                "feature": ("gpt_5_6_luna", "max"),
                "compare": ("gpt_5_6_luna", "max"),
                "screen": ("gpt_5_6_luna", "max"),
                "search": ("deepseek_pro", "high"),
                "paper": ("deepseek_pro", "high"),
                "pscreen": ("deepseek_pro", "max"),
                "report": ("deepseek_flash", "max"),
                "fetch": ("deepseek_flash", "high"),
                "amendment_review": ("gpt_5_6_luna", "max"),
                "reply_review": ("gpt_5_6_luna", "max"),
                "reply": ("gpt_5_6_luna", "max"),
            },
        )
        required = ["text", "tool_calling", "structured_output"]
        self.assertTrue(all(
            agent["required_capabilities"] == required
            for agent in agents_document["agents"].values()
        ))
        priority = ["llmhost", "openrouter", "packycode", "nubecloud"]
        self.assertTrue(all(value["configured_provider_priority"] == priority for value in snapshots.values()))
        expected_candidates = {
            "coordinator": [("nubecloud", "DeepSeek-V4-Flash"), ("llmhost", "deepseek-v4-pro")],
            "screen": [("openrouter", "openai/gpt-5.6-luna-pro"), ("packycode", "grok-4.6"), ("llmhost", "deepseek-v4-pro"), ("nubecloud", "DeepSeek-V4-Flash")],
            "pscreen": [("llmhost", "deepseek-v4-pro"), ("nubecloud", "DeepSeek-V4-Flash")],
            "search": [("nubecloud", "DeepSeek-V4-Flash"), ("llmhost", "deepseek-v4-pro")],
            "paper": [("nubecloud", "DeepSeek-V4-Flash"), ("llmhost", "deepseek-v4-pro")],
            "judge": [("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
            "feature": [("openrouter", "openai/gpt-5.6-luna-pro"), ("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
            "compare": [("openrouter", "openai/gpt-5.6-luna-pro"), ("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
            "fetch": [("nubecloud", "DeepSeek-V4-Flash"), ("llmhost", "deepseek-v4-flash"), ("packycode", "deepseek-v4-flash")],
            "report": [("nubecloud", "DeepSeek-V4-Flash"), ("llmhost", "deepseek-v4-flash"), ("packycode", "deepseek-v4-flash")],
            "amendment_review": [("openrouter", "openai/gpt-5.6-luna-pro"), ("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
            "reply_review": [("openrouter", "openai/gpt-5.6-luna-pro"), ("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
            "reply": [("openrouter", "openai/gpt-5.6-luna-pro"), ("nubecloud", "Kimi-K3"), ("packycode", "kimi-k3")],
        }
        self.assertEqual(
            {name: [(candidate["provider"], candidate["model"]) for candidate in value["candidates"]]
             for name, value in snapshots.items()},
            expected_candidates,
        )
        self.assertEqual(snapshots["feature"]["candidates"][2]["api_profile"], "anthropic")
        self.assertTrue(all(
            candidate["request_options"].get("max_tokens") == 2048
            for candidate in snapshots["compare"]["candidates"][1:]
        ))
        self.assertEqual(snapshots["fetch"]["candidates"][2]["api_profile"], "responses")
        self.assertEqual(snapshots["screen"]["candidates"][1]["api_profile"], "responses")
        self.assertRegex(snapshots["feature"]["config_sha256"], r"^[0-9a-f]{64}$")
        with tempfile.TemporaryDirectory() as directory:
            changed_agents = Path(directory) / "agents.toml"
            changed_agents.write_text(
                agents.read_text(encoding="utf-8").replace(
                    '[agents.feature]\nmodel = "gpt_5_6_luna"\nreasoning_effort = "max"',
                    '[agents.feature]\nmodel = "gpt_5_6_luna"\nreasoning_effort = "high"',
                ),
                encoding="utf-8",
            )
            changed = load_route_snapshots(
                changed_agents, routing, secrets, environ={}
            )
            self.assertNotEqual(
                changed["feature"]["config_sha256"], snapshots["feature"]["config_sha256"]
            )
        key_overridden, key_runtime = load_runtime_config(
            agents, routing, secrets,
            environ={"PATENT_NUBECLOUD_API_KEY": "override-secret"},
        )
        self.assertEqual(
            key_overridden["feature"]["config_sha256"],
            snapshots["feature"]["config_sha256"],
        )
        self.assertEqual(
            key_runtime["feature"][0].config_sha256,
            snapshots["feature"]["config_sha256"],
        )
        self.assertEqual(key_runtime["feature"][1].api_key, "override-secret")
        endpoint = "https://override.example.invalid/v1"
        endpoint_overridden, endpoint_runtime = load_runtime_config(
            agents, routing, secrets,
            environ={"PATENT_NUBECLOUD_BASE_URL": endpoint},
        )
        self.assertNotEqual(
            endpoint_overridden["feature"]["config_sha256"],
            snapshots["feature"]["config_sha256"],
        )
        self.assertEqual(
            endpoint_runtime["feature"][0].config_sha256,
            endpoint_overridden["feature"]["config_sha256"],
        )
        trailing_slash = load_route_snapshots(
            agents, routing, secrets,
            environ={"PATENT_NUBECLOUD_BASE_URL": "https://example.invalid/v1/"},
        )
        self.assertEqual(
            trailing_slash["feature"]["config_sha256"],
            snapshots["feature"]["config_sha256"],
        )
        runtime = load_runtime_candidates(
            "feature", agents, routing, secrets,
            environ={"PATENT_NUBECLOUD_API_KEY": "override-secret"},
        )
        self.assertEqual(runtime[1].api_key, "override-secret")
        self.assertNotIn("override-secret", repr(runtime[1]))
        for private in ("override-secret", endpoint, "https://example.invalid/v1"):
            self.assertNotIn(private, json.dumps(key_overridden))
            self.assertNotIn(private, json.dumps(endpoint_overridden))

    def test_key_and_raw_endpoint_are_not_persisted(self):
        snapshots = load_route_snapshots(
            ROOT / "agents" / "agents.toml",
            ROOT / "config" / "model-routing.toml",
            self.secrets,
            environ={},
        )
        workspace = self.root / "workspace"
        create_case_from_identifier(
            workspace,
            "CN202211394832.7",
            {"google_patents": lambda _identifier: {
                "status": "confirmed",
                "publication_number": "CN115600578A",
                "application_number": "CN202211394832.7",
                "evidence_ref": "https://patents.google.com/patent/CN115600578A/en",
            }},
            execution_profile="formal",
            routes=snapshots,
        )
        public_snapshot = json.dumps(snapshots)
        persisted = b"".join(
            path.read_bytes() for path in workspace.rglob("*") if path.is_file()
        )
        for private in ("test-only-key", "https://example.invalid/v1"):
            self.assertNotIn(private, public_snapshot)
            self.assertNotIn(private.encode(), persisted)

    def test_malformed_secrets_and_agent_effort_fail_closed_without_leaking_values(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        source = (ROOT / "config" / "secrets.example.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = write_test_secrets(root).read_text(encoding="utf-8")
            invalid = root / "secrets.toml"
            invalid.write_text(source.replace("store = false", "store = true", 1), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "store must be false"):
                validate_config(agents, routing, invalid, environ={})
            invalid.write_text(source.replace('api_key = "test-only-key"', 'api_key = ""', 1), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "api_key is missing or malformed"):
                validate_config(agents, routing, invalid, environ={})
            invalid.write_text(
                source.replace(
                    'base_url = "https://example.invalid/v1"',
                    'base_url = "https://example.invalid:bad/v1"',
                    1,
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "base_url is missing or malformed"):
                validate_config(agents, routing, invalid, environ={})
            env_override = root / "env-override.toml"
            env_override.write_text(
                source.replace('api_key = "test-only-key"', 'api_key = ""', 1),
                encoding="utf-8",
            )
            validate_config(
                agents, routing, env_override,
                environ={"PATENT_LLMHOST_API_KEY": "env-only-secret"},
            )
            sentinel = "secret-sentinel-value"
            invalid.write_text(source.replace('api_key = "test-only-key"', f'api_key = "{sentinel}', 1), encoding="utf-8")
            with self.assertRaises(ConfigError) as error:
                validate_config(agents, routing, invalid, environ={})
            self.assertNotIn(sentinel, str(error.exception))

            invalid_agents = root / "agents.toml"
            invalid_agents.write_text(
                agents.read_text(encoding="utf-8").replace('reasoning_effort = "max"', 'reasoning_effort = "ultra"', 1),
                encoding="utf-8",
            )
            valid = root / "valid.toml"
            valid.write_text(source, encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "reasoning_effort is unsupported"):
                validate_config(invalid_agents, routing, valid, environ={})
            invalid_routing = root / "routing.toml"
            invalid_routing.write_text(
                routing.read_text(encoding="utf-8") + "\n[routes.legacy]\nprimary = 'old'\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "unsupported top-level fields: routes"):
                validate_config(agents, invalid_routing, valid, environ={})
            duplicate_priority = root / "duplicate-priority.toml"
            duplicate_priority.write_text(
                routing.read_text(encoding="utf-8").replace(
                    '  "nubecloud",', '  "llmhost",', 1
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "unique provider names"):
                validate_config(agents, duplicate_priority, valid, environ={})

    def test_response_store_and_effort_audit_match_endpoint_support(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        secrets = self.secrets
        runtime = load_runtime_candidates("screen", agents, routing, secrets, environ={})
        response_candidate = runtime[1]
        self.assertIs(response_candidate.store, False)
        self.assertIsNone(response_candidate.reasoning_effort_applied)
        self.assertEqual(response_candidate.effort_mode, "model_tier_only")
        self.assertIsNone(response_candidate.compatibility_error)
        self.assertEqual(response_candidate.transport, "langchain_openai_responses")

        with tempfile.TemporaryDirectory() as directory:
            enabled = write_test_secrets(Path(directory), effort=True)
            first, second = load_runtime_candidates(
                "coordinator", agents, routing, enabled, environ={}
            )[:2]
            self.assertEqual(first.reasoning_effort_requested, "high")
            self.assertEqual(first.reasoning_effort_applied, "high")
            self.assertEqual(first.effort_mode, "api_parameter")
            self.assertEqual(second.reasoning_effort_requested, "high")
            self.assertEqual(second.reasoning_effort_applied, "high")
            self.assertEqual(second.effort_mode, "api_parameter")
            feature = load_runtime_candidates(
                "feature", agents, routing, enabled, environ={}
            )[0]
            self.assertEqual(feature.reasoning_effort_requested, "max")
            self.assertIsNone(feature.reasoning_effort_applied)
            self.assertEqual(feature.effort_mode, "model_tier_only")

    def test_concrete_candidate_model_does_not_depend_on_provider_alias_table(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        source = self.secrets.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            secrets = Path(directory) / "secrets.toml"
            secrets.write_text(
                source.replace('deepseek_pro = "test-pro"\n', "", 1),
                encoding="utf-8",
            )
            snapshot = load_route_snapshots(
                agents, routing, secrets, environ={}
            )["judge"]
            self.assertIsNone(snapshot["candidates"][0]["compatibility_error"])
            self.assertEqual(snapshot["candidates"][0]["model"], "Kimi-K3")
            candidate = load_runtime_candidates(
                "judge", agents, routing, secrets, environ={}
            )[0]
            self.assertIsNone(candidate.compatibility_error)
            self.assertEqual(candidate.model, "Kimi-K3")
            self.assertEqual(candidate.config_sha256, snapshot["config_sha256"])

    def test_example_and_missing_required_capabilities_fail_closed(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        example = (ROOT / "config" / "secrets.example.toml").read_text(encoding="utf-8")
        for protocol in (
            "anthropic", "openai_responses", "openai_chat_completions"
        ):
            self.assertIn(f'protocol = "{protocol}"', example)
        with self.assertRaisesRegex(ConfigError, "missing or malformed"):
            validate_config(
                agents, routing, ROOT / "config" / "secrets.example.toml", environ={}
            )

        for capability in ("tool_calling", "structured_output"):
            changed = self.root / f"routing-{capability}.toml"
            changed.write_text(
                routing.read_text(encoding="utf-8").replace(
                    f', "{capability}"', ""
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "lacks required capabilities"):
                validate_config(agents, changed, self.secrets, environ={})

    def test_local_secrets_path_is_git_ignored(self):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "config/secrets.local.toml"],
            cwd=ROOT,
            check=False,
        )
        self.assertEqual(ignored.returncode, 0)


class CheckpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_business_table_and_private_checkpoint_resume_together(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "workflow.sqlite"
            state = {
                "case_id": "CN115600578A",
                "task_id": "target-fetch",
                "attempt_id": "attempt-1",
                "artifact_path": "attempts/target-fetch/attempt-1/result.json",
                "waiting_input_type": "pdf",
                "node_position": "start",
            }
            with mock.patch.dict(os.environ, {"LANGSMITH_TRACING": "true"}), mock.patch(
                "patent_review.graph.ls.tracing_context",
                wraps=__import__("langsmith").tracing_context,
            ) as tracing:
                first = await run_checkpoint(database, state["case_id"], state)
                with contextlib.closing(connect(database)) as connection:
                    connection.execute("INSERT INTO cases(case_id) VALUES (?)", (state["case_id"],))
                second = await run_checkpoint(database, state["case_id"], None)

            self.assertEqual(first["node_position"], "waiting")
            self.assertEqual(second["node_position"], "complete")
            self.assertEqual(set(second), TECHNICAL_FIELDS)
            self.assertEqual(tracing.call_count, 2)
            self.assertTrue(all(call.kwargs == {"enabled": False} for call in tracing.call_args_list))
            with contextlib.closing(connect(database)) as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertEqual(
                    connection.execute("SELECT case_id FROM cases").fetchone()[0],
                    state["case_id"],
                )
            self.assertTrue({"cases", "schema_migrations", "checkpoints", "writes"} <= tables)
            self.assertNotIn(b"messages", database.read_bytes())

            private_state = dict(state, messages="user interaction body")
            with self.assertRaisesRegex(ValueError, "only technical fields"):
                await run_checkpoint(database, state["case_id"], private_state)
            self.assertNotIn(b"user interaction body", database.read_bytes())


class CliTest(unittest.TestCase):
    def test_help_and_config_validation(self):
        output = io.StringIO()
        with self.assertRaises(SystemExit) as exit_status, contextlib.redirect_stdout(output):
            cli.main(["--help"])
        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn("usage: patent", output.getvalue())

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(output):
            self.assertEqual(
                cli.main(
                    [
                        "config",
                        "validate",
                        "--agents-config",
                        str(ROOT / "agents" / "agents.toml"),
                        "--routing-config",
                        str(ROOT / "config" / "model-routing.toml"),
                        "--secrets-file",
                        str(write_test_secrets(Path(directory))),
                    ]
                ),
                0,
            )


if __name__ == "__main__":
    unittest.main()

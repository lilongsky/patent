import contextlib
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.config import ConfigError, load_route_snapshots, validate_config  # noqa: E402
from patent_review.db import MigrationError, connect, migrate  # noqa: E402
from patent_review.graph import TECHNICAL_FIELDS, run_checkpoint  # noqa: E402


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
    def test_environment_capabilities_and_secret_references(self):
        agents = ROOT / "agents" / "agents.toml"
        routing = ROOT / "config" / "model-routing.toml"
        validate_config(agents, routing, environ={"DEEPSEEK_API_KEY": "test"})
        snapshots = load_route_snapshots(
            agents, routing, environ={"DEEPSEEK_API_KEY": "test"}
        )
        self.assertEqual(set(snapshots), {"coordinator", "feature", "fetch"})
        self.assertEqual(snapshots["feature"]["primary_provider"], "deepseek")
        self.assertRegex(snapshots["feature"]["config_sha256"], r"^[0-9a-f]{64}$")
        with self.assertRaisesRegex(ConfigError, "DEEPSEEK_API_KEY is not set"):
            validate_config(agents, routing, environ={})

        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "routing.toml"
            text = routing.read_text(encoding="utf-8")
            invalid.write_text(text.replace(', "structured_output"', ""), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "lacks capabilities: structured_output"):
                validate_config(agents, invalid, environ={"DEEPSEEK_API_KEY": "test"})
            invalid.write_text(
                text.replace('secret_env = "DEEPSEEK_API_KEY"', 'secret_env = "DEEPSEEK_API_KEY"\napi_key = "leak"'),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "contains a secret value"):
                validate_config(agents, invalid, environ={"DEEPSEEK_API_KEY": "test"})

    def test_responses_protocol_requires_store_false(self):
        agents = ROOT / "agents" / "agents.toml"
        source = (ROOT / "config" / "model-routing.toml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            routing = Path(directory) / "routing.toml"
            routing.write_text(
                source.replace("openai_chat_completions", "openai_responses"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "store must be false"):
                validate_config(agents, routing, environ={"DEEPSEEK_API_KEY": "test"})
            routing.write_text(
                source.replace(
                    'protocol = "openai_chat_completions"',
                    'protocol = "openai_responses"\nstore = false',
                ),
                encoding="utf-8",
            )
            validate_config(agents, routing, environ={"DEEPSEEK_API_KEY": "test"})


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

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test"}), contextlib.redirect_stdout(output):
            self.assertEqual(
                cli.main(
                    [
                        "config",
                        "validate",
                        "--agents-config",
                        str(ROOT / "agents" / "agents.toml"),
                        "--routing-config",
                        str(ROOT / "config" / "model-routing.toml"),
                    ]
                ),
                0,
            )


if __name__ == "__main__":
    unittest.main()

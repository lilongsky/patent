import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli, runner  # noqa: E402
import patent_review.db as db_module  # noqa: E402
from patent_review.artifacts import ArtifactError  # noqa: E402
from patent_review.db import (  # noqa: E402
    BusinessRuleError,
    CaseLockedError,
    case_lock,
    case_status,
    clear_selection,
    connect,
    create_case,
    create_running_attempt,
    create_task,
    current_selection,
    migrate,
    record_route_snapshot,
    register_artifact,
    resolve_case,
    select_attempt,
    terminate_attempt,
)


class M1TestCase(unittest.TestCase):
    case_id = "CN115600578A"
    application_id = "CN202211394832.7"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case(
            self.workspace_root,
            self.case_id,
            self.case_id,
            [self.application_id],
        )
        self.case_workspace = self.workspace_root / self.case_id
        self.database = self.case_workspace / "workflow.sqlite"

    def tearDown(self):
        self.temporary.cleanup()

    def add_task(self, task_key: str, role: str) -> None:
        create_task(self.database, self.case_id, task_key, role)
        record_route_snapshot(
            self.database,
            self.case_id,
            task_key,
            1,
            primary_provider="local-test",
            primary_protocol="openai_chat_completions",
            primary_model="fake-model",
            config_sha256="a" * 64,
        )

    def attempt_directory(self, task_key: str, attempt_id: str) -> Path:
        directory = self.case_workspace / "attempts" / task_key.replace(":", "_") / attempt_id
        directory.mkdir(parents=True)
        return directory

    def create_attempt(self, task_key: str, attempt_id: str) -> Path:
        directory = self.attempt_directory(task_key, attempt_id)
        create_running_attempt(
            self.database,
            self.case_workspace,
            self.case_id,
            task_key,
            attempt_id,
            1,
            directory.relative_to(self.case_workspace).as_posix(),
            capacity_acquired=True,
        )
        return directory

    def complete_artifact(
        self,
        task_key: str,
        attempt_id: str,
        payload: bytes,
    ) -> dict:
        directory = self.create_attempt(task_key, attempt_id)
        temporary = directory / ".result.tmp"
        final = directory / "result.json"
        temporary.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        artifact = register_artifact(
            self.database,
            self.case_workspace,
            self.case_id,
            task_key,
            attempt_id,
            temporary.relative_to(self.case_workspace).as_posix(),
            final.relative_to(self.case_workspace).as_posix(),
            "result",
            digest,
        )
        terminate_attempt(
            self.database,
            self.case_id,
            task_key,
            attempt_id,
            "completed",
        )
        return artifact


class MigrationAndCaseTest(M1TestCase):
    def test_same_database_concurrent_migrate_is_serialized(self):
        database = Path(self.temporary.name) / "concurrent-migrate" / "workflow.sqlite"
        barrier = threading.Barrier(2)
        real_lock = db_module._advisory_lock

        @contextlib.contextmanager
        def synchronized_lock(path, *, nonblocking):
            if path.name == ".workflow.sqlite.migrate.lock":
                barrier.wait()
            with real_lock(path, nonblocking=nonblocking):
                yield

        with mock.patch.object(db_module, "_advisory_lock", synchronized_lock):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(migrate, database) for _ in range(2)]
                for future in futures:
                    future.result(timeout=5)

        with contextlib.closing(connect(database)) as connection:
            self.assertEqual(
                connection.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall(),
                [(1,), (2,), (3,), (4,), (5,), (6,)],
            )
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_forward_schema_keeps_001_frozen(self):
        self.assertEqual(
            hashlib.sha256((ROOT / "migrations" / "001_core.sql").read_bytes()).hexdigest(),
            "cf385e114c3225c373c5b2a14243ec1955286542e5a55a539981d0458754c574",
        )
        with contextlib.closing(connect(self.database)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            versions = connection.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall()
            migration_004_sha256 = connection.execute(
                "SELECT sha256 FROM schema_migrations WHERE version = 4"
            ).fetchone()[0]
            route_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(route_candidates)")
            }
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue(
            {
                "cases", "case_aliases", "tasks", "attempts", "task_selections",
                "artifacts", "model_calls", "tool_calls", "route_snapshots",
                "route_candidates",
            }
            <= tables
        )
        self.assertEqual(versions, [
            (1, "001_core.sql"), (2, "002_business_core.sql"),
            (3, "003_ordered_routes.sql"), (4, "004_tool_calls_immutable.sql"),
            (5, "005_explicit_route_fields.sql"), (6, "006_reply_agent_roles.sql"),
        ])
        self.assertTrue({"api_profile", "request_options_json"} <= route_columns)
        self.assertEqual(
            migration_004_sha256,
            hashlib.sha256((ROOT / "migrations" / "004_tool_calls_immutable.sql").read_bytes()).hexdigest(),
        )
        migrate(self.database)

    def test_resolve_forward_migrates_001_only_database(self):
        legacy_root = Path(self.temporary.name) / "legacy-workspace"
        legacy_case = legacy_root / "CN999999997A"
        legacy_case.mkdir(parents=True)
        migrations = Path(self.temporary.name) / "legacy-migrations"
        migrations.mkdir()
        shutil.copy(ROOT / "migrations" / "001_core.sql", migrations)
        database = legacy_case / "workflow.sqlite"
        migrate(database, migrations)
        with contextlib.closing(connect(database)) as connection:
            connection.execute("INSERT INTO cases(case_id) VALUES ('CN999999997A')")
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'case_aliases'"
                ).fetchone()
            )

        self.assertEqual(resolve_case(legacy_root, "CN999999997A")[0], "CN999999997A")
        self.assertEqual(case_status(legacy_root, "CN999999997A")["case_id"], "CN999999997A")
        with contextlib.closing(connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT version, name FROM schema_migrations ORDER BY version"
                ).fetchall(),
                [
                    (1, "001_core.sql"), (2, "002_business_core.sql"),
                    (3, "003_ordered_routes.sql"),
                    (4, "004_tool_calls_immutable.sql"),
                    (5, "005_explicit_route_fields.sql"),
                    (6, "006_reply_agent_roles.sql"),
                ],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT alias FROM case_aliases WHERE case_id = 'CN999999997A'"
                ).fetchone()[0],
                "CN999999997A",
            )
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(
            hashlib.sha256((ROOT / "migrations" / "001_core.sql").read_bytes()).hexdigest(),
            "cf385e114c3225c373c5b2a14243ec1955286542e5a55a539981d0458754c574",
        )

    def test_004_upgrades_001_to_003_database(self):
        legacy = Path(self.temporary.name) / "legacy-v3"
        migrations = legacy / "migrations"
        migrations.mkdir(parents=True)
        for name in (
            "001_core.sql", "002_business_core.sql", "003_ordered_routes.sql",
        ):
            shutil.copy(ROOT / "migrations" / name, migrations)
        database = legacy / "workflow.sqlite"
        migrate(database, migrations)
        with contextlib.closing(connect(database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall(), [(1,), (2,), (3,)])
            connection.execute(
                "INSERT INTO cases(case_id, original_input) VALUES (?, ?)",
                (self.case_id, self.case_id),
            )
            connection.execute(
                "INSERT INTO tasks VALUES (?, 'feature', 'feature', 'created')",
                (self.case_id,),
            )
            connection.execute(
                """
                INSERT INTO route_snapshots VALUES (
                    ?, 'feature', 1, 'provider', 'openai_chat_completions', 'model',
                    NULL, NULL, NULL, ?, 'created'
                )
                """,
                (self.case_id, "a" * 64),
            )
            connection.execute(
                """
                INSERT INTO attempts(
                    case_id, task_key, attempt_id, execution_version, attempt_dir,
                    status, execution_mode, source_attempt_id, started_at, finished_at, error_class
                ) VALUES (?, 'feature', 'attempt_001', 1, 'attempts/feature/attempt_001',
                          'completed', 'run', NULL, 'started', 'finished', NULL)
                """,
                (self.case_id,),
            )
            connection.execute(
                """
                INSERT INTO tool_calls(
                    case_id, task_key, attempt_id, call_seq, tool_call_id, tool_name,
                    status, started_at, finished_at, args_json, result_summary_json
                ) VALUES (?, 'feature', 'attempt_001', 1, 'tool-1', 'read_file',
                          'completed', 'started', 'finished', '{}', '{"status":"success"}')
                """,
                (self.case_id,),
            )
        shutil.copy(ROOT / "migrations" / "004_tool_calls_immutable.sql", migrations)
        migrate(database, migrations)
        with contextlib.closing(connect(database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall(), [
                (1, "001_core.sql"), (2, "002_business_core.sql"),
                (3, "003_ordered_routes.sql"), (4, "004_tool_calls_immutable.sql"),
            ])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool calls cannot be deleted"):
                connection.execute("DELETE FROM tool_calls WHERE call_seq = 1")

    def test_v2_same_provider_fallback_migrates_without_losing_attribution(self):
        legacy = Path(self.temporary.name) / "legacy-v2"
        migrations = legacy / "migrations"
        migrations.mkdir(parents=True)
        for name in ("001_core.sql", "002_business_core.sql"):
            shutil.copy(ROOT / "migrations" / name, migrations)
        database = legacy / "workflow.sqlite"
        migrate(database, migrations)
        digest = "a" * 64
        config_digest = "b" * 64
        with contextlib.closing(connect(database)) as connection:
            connection.execute(
                "INSERT INTO cases(case_id, original_input) VALUES (?, ?)",
                (self.case_id, self.case_id),
            )
            connection.execute(
                "INSERT INTO tasks VALUES (?, 'feature', 'feature', '2026-01-01T00:00:00Z')",
                (self.case_id,),
            )
            connection.execute(
                """
                INSERT INTO route_snapshots VALUES (
                    ?, 'feature', 1,
                    'same-provider', 'openai_chat_completions', 'legacy-pro',
                    'same-provider', 'openai_responses', 'legacy-flash',
                    ?, '2026-01-01T00:00:00Z'
                )
                """,
                (self.case_id, config_digest),
            )
            connection.execute(
                """
                INSERT INTO attempts VALUES (
                    ?, 'feature', 'attempt-1', 1, 'attempts/feature/attempt-1',
                    'completed', 'run', NULL,
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:03Z', NULL
                )
                """,
                (self.case_id,),
            )
            connection.execute(
                """
                INSERT INTO artifacts VALUES (
                    ?, 'feature', 'attempt-1', 'attempts/feature/attempt-1/result.json',
                    'feature_result', ?, 2, 'passed', '2026-01-01T00:00:03Z'
                )
                """,
                (self.case_id, digest),
            )
            connection.execute(
                """
                INSERT INTO task_selections VALUES (
                    ?, 'feature', 1, 'select', 'attempt-1',
                    'attempts/feature/attempt-1/result.json', ?,
                    'coordinator', '2026-01-01T00:00:04Z'
                )
                """,
                (self.case_id, digest),
            )
            connection.executemany(
                """
                INSERT INTO model_calls(
                    case_id, task_key, attempt_id, call_seq,
                    provider, protocol, model, route_step, status,
                    prompt_sha256, config_sha256, started_at, finished_at
                ) VALUES (?, 'feature', 'attempt-1', ?, 'same-provider', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        self.case_id, 1, "openai_chat_completions", "legacy-pro",
                        "primary", "failed", digest, config_digest,
                        "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z",
                    ),
                    (
                        self.case_id, 2, "openai_responses", "legacy-flash",
                        "fallback", "failed", digest, config_digest,
                        "2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z",
                    ),
                    (
                        self.case_id, 3, "openai_responses", "legacy-flash",
                        "retry", "completed", digest, config_digest,
                        "2026-01-01T00:00:02Z", "2026-01-01T00:00:03Z",
                    ),
                ],
            )
            connection.commit()

        migrate(database)
        with contextlib.closing(connect(database)) as connection:
            candidates = connection.execute(
                """
                SELECT position, provider, protocol, model
                FROM route_candidates ORDER BY position
                """
            ).fetchall()
            model_positions = connection.execute(
                "SELECT call_seq, candidate_position FROM model_calls ORDER BY call_seq"
            ).fetchall()
            selected = connection.execute(
                """
                SELECT a.candidate_position, c.provider, c.protocol, c.model
                FROM task_selections AS s
                JOIN attempts AS a USING(case_id, task_key, attempt_id)
                JOIN route_candidates AS c
                  ON c.case_id = a.case_id AND c.task_key = a.task_key
                 AND c.execution_version = a.execution_version
                 AND c.position = a.candidate_position
                WHERE s.action = 'select'
                """
            ).fetchone()
        self.assertEqual(candidates, [
            (1, "same-provider", "openai_chat_completions", "legacy-pro"),
            (2, "same-provider", "openai_responses", "legacy-flash"),
        ])
        self.assertEqual(model_positions, [(1, 1), (2, 2), (3, 2)])
        self.assertEqual(selected, (2, "same-provider", "openai_responses", "legacy-flash"))

    def test_concurrent_case_creation_cannot_duplicate_alias(self):
        concurrent_root = Path(self.temporary.name) / "concurrent-workspace"
        alias = "CN202211360509.1"
        barrier = threading.Barrier(2)

        def create(case_id: str):
            barrier.wait()
            try:
                create_case(concurrent_root, case_id, case_id, [alias])
            except BusinessRuleError:
                return None
            return case_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ("CN999999991A", "CN999999992A")))

        winners = [case_id for case_id in results if case_id is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(resolve_case(concurrent_root, alias)[0], winners[0])
        owners = []
        for database in concurrent_root.glob("*/workflow.sqlite"):
            with contextlib.closing(sqlite3.connect(database)) as connection:
                owners.extend(
                    row[0]
                    for row in connection.execute(
                        "SELECT case_id FROM case_aliases WHERE alias = ?", (alias,)
                    )
                )
        self.assertEqual(owners, winners)

    def test_exact_alias_creation_resolution_status_and_cli(self):
        self.assertEqual(resolve_case(self.workspace_root, self.application_id)[0], self.case_id)
        self.assertIsNone(resolve_case(self.workspace_root, self.case_id.lower()))
        status = case_status(self.workspace_root, self.application_id)
        self.assertEqual(status["case_id"], self.case_id)
        self.assertEqual(
            {row["alias"] for row in status["aliases"]},
            {self.case_id, self.application_id},
        )

        with self.assertRaisesRegex(BusinessRuleError, "exact canonical"):
            create_case(self.workspace_root, "CN115600578", "CN115600578")
        self.assertFalse((self.workspace_root / "CN115600578").exists())
        with self.assertRaisesRegex(BusinessRuleError, "another canonical case"):
            create_case(
                self.workspace_root,
                "CN999999999A",
                "CN999999999A",
                [self.application_id],
            )
        self.assertFalse((self.workspace_root / "CN999999999A").exists())
        with self.assertRaisesRegex(BusinessRuleError, "publication number"):
            create_case(
                self.workspace_root,
                "CN202211360507.5",
                "CN202211360507.5",
                ["CN999999998A"],
            )

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(
                cli.main(
                    [
                        "case", "status", self.application_id,
                        "--workspace-root", str(self.workspace_root),
                    ]
                ),
                0,
            )
        self.assertEqual(json.loads(output.getvalue())["case_id"], self.case_id)

    def test_case_advisory_lock_rejects_second_runner(self):
        with case_lock(self.case_workspace):
            with self.assertRaises(CaseLockedError):
                with case_lock(self.case_workspace):
                    pass


class AttemptTest(M1TestCase):
    def test_capacity_order_unique_running_and_terminal_immutability(self):
        self.add_task("feature", "feature")
        first = self.attempt_directory("feature", "attempt_001")
        with self.assertRaisesRegex(BusinessRuleError, "capacity"):
            create_running_attempt(
                self.database,
                self.case_workspace,
                self.case_id,
                "feature",
                "attempt_001",
                1,
                first.relative_to(self.case_workspace).as_posix(),
                capacity_acquired=False,
            )
        create_running_attempt(
            self.database,
            self.case_workspace,
            self.case_id,
            "feature",
            "attempt_001",
            1,
            first.relative_to(self.case_workspace).as_posix(),
            capacity_acquired=True,
        )
        second = self.attempt_directory("feature", "attempt_002")
        with self.assertRaisesRegex(BusinessRuleError, "running attempt"):
            create_running_attempt(
                self.database,
                self.case_workspace,
                self.case_id,
                "feature",
                "attempt_002",
                1,
                second.relative_to(self.case_workspace).as_posix(),
                capacity_acquired=True,
            )
        with contextlib.closing(connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO attempts(
                        case_id, task_key, attempt_id, execution_version,
                        attempt_dir, status, started_at
                    ) VALUES (?, 'feature', 'attempt_direct', 1,
                        'attempts/feature/attempt_direct', 'running', 'now')
                    """,
                    (self.case_id,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    DELETE FROM attempts
                    WHERE case_id = ? AND task_key = 'feature' AND attempt_id = 'attempt_001'
                    """,
                    (self.case_id,),
                )

        terminate_attempt(
            self.database,
            self.case_id,
            "feature",
            "attempt_001",
            "completed",
        )
        with self.assertRaisesRegex(BusinessRuleError, "immutable"):
            terminate_attempt(
                self.database,
                self.case_id,
                "feature",
                "attempt_001",
                "failed",
                error_class="late_failure",
            )
        with contextlib.closing(connect(self.database)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    UPDATE attempts SET status = 'failed', finished_at = 'later'
                    WHERE case_id = ? AND task_key = 'feature' AND attempt_id = 'attempt_001'
                    """,
                    (self.case_id,),
                )
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM attempts WHERE case_id = ? AND task_key = 'feature'",
                    (self.case_id,),
                ).fetchone()[0],
                "completed",
            )


class ToolCallTest(M1TestCase):
    def test_tool_calls_are_immutable_and_atomically_bind_artifacts(self):
        self.add_task("feature", "feature")
        directory = self.create_attempt("feature", "attempt_001")
        with contextlib.closing(connect(self.database)) as connection:
            for call_seq in range(1, 5):
                connection.execute(
                    """
                    INSERT INTO tool_calls(
                        case_id, task_key, attempt_id, call_seq, tool_call_id,
                        tool_name, status, started_at, args_json
                    ) VALUES (?, 'feature', 'attempt_001', ?, ?, 'read_file',
                              'running', 'started', ?)
                    """,
                    (self.case_id, call_seq, f"tool-{call_seq}", '{"path":"input"}'),
                )
            for statement, params in (
                (
                    "UPDATE tool_calls SET args_json = ? WHERE call_seq = 1",
                    ('{"path":"forged"}',),
                ),
                (
                    "UPDATE tool_calls SET tool_name = 'forged' WHERE call_seq = 1",
                    (),
                ),
                (
                    "UPDATE tool_calls SET started_at = 'forged' WHERE call_seq = 1",
                    (),
                ),
                (
                    "UPDATE tool_calls SET call_seq = 9 WHERE call_seq = 1",
                    (),
                ),
            ):
                with self.subTest(statement=statement), self.assertRaisesRegex(
                    sqlite3.IntegrityError, "tool call identity is immutable"
                ):
                    connection.execute(statement, params)
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "running tool call may only terminate"
            ):
                connection.execute(
                    "UPDATE tool_calls SET status = 'completed' WHERE call_seq = 1"
                )
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "running tool call may only terminate"
            ):
                connection.execute(
                    "UPDATE tool_calls SET status = 'completed', finished_at = ' ' WHERE call_seq = 1"
                )
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "running tool call may only terminate"
            ):
                connection.execute(
                    "UPDATE tool_calls SET result_summary_json = '{}' WHERE call_seq = 1"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool calls cannot be deleted"):
                connection.execute("DELETE FROM tool_calls WHERE call_seq = 4")
            for call_seq, status in enumerate(("completed", "failed", "interrupted"), 1):
                connection.execute(
                    """
                    UPDATE tool_calls
                    SET status = ?, finished_at = 'finished', result_summary_json = ?,
                        error_class = ?
                    WHERE call_seq = ?
                    """,
                    (
                        status, json.dumps({"status": status}),
                        None if status == "completed" else "runner_interrupted",
                        call_seq,
                    ),
                )
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "terminal tool call is immutable"
            ):
                connection.execute(
                    "UPDATE tool_calls SET result_summary_json = '{}' WHERE call_seq = 1"
                )
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, "terminal tool call is immutable"
            ):
                connection.execute(
                    "UPDATE tool_calls SET status = 'running', finished_at = NULL WHERE call_seq = 1"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool calls cannot be deleted"):
                connection.execute("DELETE FROM tool_calls WHERE call_seq = 1")
            self.assertEqual(connection.execute(
                "SELECT status, finished_at FROM tool_calls WHERE call_seq = 1"
            ).fetchone(), ("completed", "finished"))

        temporary = directory / ".tool.tmp"
        final = directory / "tool.json"
        payload = b"tool artifact"
        temporary.write_bytes(payload)
        artifact = register_artifact(
            self.database, self.case_workspace, self.case_id, "feature", "attempt_001",
            temporary.relative_to(self.case_workspace).as_posix(),
            final.relative_to(self.case_workspace).as_posix(), "tool_result",
            hashlib.sha256(payload).hexdigest(),
        )
        runner._record_tool_start(
            self.database, self.case_id, "feature", "attempt_001", 5, "read_file",
            execution_profile="fixture", args={"relative_path": artifact["relative_path"]},
        )
        runner._record_tool_end(
            self.database, self.case_id, "feature", "attempt_001", 5,
            {"status": "success"}, artifact=artifact,
        )
        with contextlib.closing(connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT status, finished_at, result_summary_json, artifact_path, artifact_sha256
                FROM tool_calls WHERE call_seq = 5
                """
            ).fetchone()
        self.assertEqual(row[0], "completed")
        self.assertTrue(row[1])
        self.assertEqual(json.loads(row[2])["size_bytes"], len(payload))
        self.assertEqual(row[3:], (artifact["relative_path"], artifact["sha256"]))


class ArtifactTest(M1TestCase):
    def test_artifact_boundaries_hash_and_registration(self):
        self.add_task("feature", "feature")
        directory = self.create_attempt("feature", "attempt_001")
        temporary = directory / ".result.tmp"
        payload = b"validated feature result"
        temporary.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        relative_temp = temporary.relative_to(self.case_workspace).as_posix()
        relative_final = (directory / "result.json").relative_to(self.case_workspace).as_posix()

        for bad_final in (str(directory / "absolute.json"), "../escape.json"):
            with self.subTest(path=bad_final), self.assertRaises(ArtifactError):
                register_artifact(
                    self.database, self.case_workspace, self.case_id,
                    "feature", "attempt_001", relative_temp, bad_final, "result", digest,
                )

        outside = Path(self.temporary.name) / "outside.json"
        outside.write_bytes(payload)
        symlink = directory / "linked.tmp"
        symlink.symlink_to(outside)
        with self.assertRaisesRegex(ArtifactError, "symlink"):
            register_artifact(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001",
                symlink.relative_to(self.case_workspace).as_posix(),
                relative_final, "result", digest,
            )
        with self.assertRaisesRegex(ArtifactError, "mismatch"):
            register_artifact(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001", relative_temp, relative_final,
                "result", "0" * 64,
            )
        self.assertTrue(temporary.exists())

        artifact = register_artifact(
            self.database, self.case_workspace, self.case_id,
            "feature", "attempt_001", relative_temp, relative_final, "result", digest,
        )
        self.assertFalse(temporary.exists())
        self.assertEqual((self.case_workspace / artifact["relative_path"]).read_bytes(), payload)
        with contextlib.closing(connect(self.database)) as connection:
            row = connection.execute(
                """
                SELECT relative_path, sha256, size_bytes, validation_status
                FROM artifacts WHERE case_id = ?
                """,
                (self.case_id,),
            ).fetchone()
        self.assertEqual(row, (relative_final, digest, len(payload), "passed"))
        self.assertNotIn(payload, self.database.read_bytes())

        terminate_attempt(
            self.database, self.case_id, "feature", "attempt_001", "completed"
        )
        (self.case_workspace / relative_final).write_bytes(b"tampered")
        with self.assertRaisesRegex(BusinessRuleError, "hash"):
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001", relative_final, digest,
                actor="coordinator", expected_role="feature",
            )
        with contextlib.closing(connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM task_selections").fetchone()[0],
                0,
            )


class SelectionTest(M1TestCase):
    def test_selection_history_role_hash_and_prerequisites(self):
        self.add_task("feature", "feature")
        feature_one = self.complete_artifact("feature", "attempt_001", b"feature one")
        with self.assertRaisesRegex(BusinessRuleError, "role"):
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001", feature_one["relative_path"], feature_one["sha256"],
                actor="coordinator", expected_role="search",
            )
        self.assertEqual(
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001", feature_one["relative_path"], feature_one["sha256"],
                actor="coordinator", expected_role="feature",
            ),
            1,
        )
        self.assertEqual(clear_selection(self.database, self.case_id, "feature", actor="user"), 2)
        self.assertIsNone(current_selection(self.database, self.case_id, "feature"))
        self.assertEqual(
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_001", feature_one["relative_path"], feature_one["sha256"],
                actor="user", expected_role="feature",
            ),
            3,
        )
        feature_two = self.complete_artifact("feature", "attempt_002", b"feature two")
        self.assertEqual(
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "feature", "attempt_002", feature_two["relative_path"], feature_two["sha256"],
                actor="coordinator", expected_role="feature",
            ),
            4,
        )
        self.assertEqual(current_selection(self.database, self.case_id, "feature")["attempt_id"], "attempt_002")

        self.add_task("compare:D1", "compare")
        compare = self.complete_artifact("compare:D1", "attempt_001", b"compare")
        with self.assertRaisesRegex(BusinessRuleError, "required task"):
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "compare:D1", "attempt_001", compare["relative_path"], compare["sha256"],
                actor="coordinator", expected_role="compare", required_task_keys=["missing"],
            )
        self.assertEqual(
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "compare:D1", "attempt_001", compare["relative_path"], compare["sha256"],
                actor="coordinator", expected_role="compare", required_task_keys=["feature"],
            ),
            1,
        )

        self.add_task("judge", "judge")
        judge = self.complete_artifact("judge", "attempt_001", b"judge")
        (self.case_workspace / compare["relative_path"]).write_bytes(b"tampered compare")
        with self.assertRaisesRegex(BusinessRuleError, "hash"):
            select_attempt(
                self.database, self.case_workspace, self.case_id,
                "judge", "attempt_001", judge["relative_path"], judge["sha256"],
                actor="coordinator", expected_role="judge", required_task_keys=["compare:D1"],
            )

        with contextlib.closing(connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM task_selections WHERE task_key = 'judge'"
                ).fetchone()[0],
                0,
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    UPDATE task_selections SET actor = 'user'
                    WHERE case_id = ? AND task_key = 'feature' AND selection_seq = 1
                    """,
                    (self.case_id,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    DELETE FROM task_selections
                    WHERE case_id = ? AND task_key = 'feature' AND selection_seq = 1
                    """,
                    (self.case_id,),
                )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM task_selections WHERE task_key = 'feature'"
                ).fetchone()[0],
                4,
            )


if __name__ == "__main__":
    unittest.main()

import fcntl
import hashlib
import os
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from .artifacts import ArtifactError, SHA256, commit_file, relative_path, secure_path, sha256_file
from .config import _is_sensitive_request_option_key


MIGRATION_NAME = re.compile(r"^(\d+)_([a-z0-9_]+)\.sql$")
PUBLICATION_NUMBER = re.compile(r"^CN[0-9]{6,12}[A-Z][0-9]?$")
APPLICATION_NUMBER = re.compile(r"^CN[0-9]{12}\.[0-9]$")
ERROR_CLASS = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
PROTOCOLS = {"anthropic", "openai_responses", "openai_chat_completions"}
TERMINAL_ATTEMPT_STATUSES = {"completed", "partial", "failed", "cancelled"}


class MigrationError(RuntimeError):
    pass


class BusinessRuleError(RuntimeError):
    pass


class CaseLockedError(BusinessRuleError):
    pass


class CaseNotFoundError(BusinessRuleError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_request_options(value: object) -> dict:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise BusinessRuleError("route request_options must be a TOML/JSON object")
    try:
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        raise BusinessRuleError("route request_options must be JSON-compatible") from None

    def contains_secret(item: object) -> bool:
        if isinstance(item, dict):
            for key, nested in item.items():
                if _is_sensitive_request_option_key(key):
                    return True
                if contains_secret(nested):
                    return True
        if isinstance(item, list):
            return any(contains_secret(nested) for nested in item)
        return False

    if contains_secret(value):
        raise BusinessRuleError("route request_options contain credentials or endpoints")
    return dict(value)


def _migration_directory() -> Path:
    installed = Path(__file__).with_name("migrations")
    return installed if installed.is_dir() else Path(__file__).parents[2] / "migrations"


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=30000")
    return connection


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


@contextmanager
def _advisory_lock(path: Path, *, nonblocking: bool) -> Iterator[None]:
    lock_file = path.open("a+")
    try:
        operation = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(lock_file.fileno(), operation)
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


@contextmanager
def case_lock(case_workspace: Path) -> Iterator[None]:
    if case_workspace.is_symlink():
        raise BusinessRuleError("case workspace must not be a symlink")
    case_workspace.mkdir(parents=True, exist_ok=True)
    try:
        with _advisory_lock(case_workspace / ".runner.lock", nonblocking=True):
            yield
    except BlockingIOError as error:
        raise CaseLockedError(f"case already has an active runner: {case_workspace.name}") from error


def _quote(connection: sqlite3.Connection, value: object) -> str:
    return connection.execute("SELECT quote(?)", (value,)).fetchone()[0]


def _migrate_locked(path: Path, migrations: Path | None = None) -> None:
    directory = _migration_directory() if migrations is None else migrations
    entries = []
    for migration in sorted(directory.glob("*.sql")):
        match = MIGRATION_NAME.fullmatch(migration.name)
        if not match:
            raise MigrationError(f"invalid migration filename: {migration.name}")
        entries.append(
            (int(match.group(1)), migration.name, hashlib.sha256(migration.read_bytes()).hexdigest(), migration)
        )
    entries.sort(key=lambda entry: entry[0])
    versions = [entry[0] for entry in entries]
    if not entries or len(versions) != len(set(versions)):
        raise MigrationError("migrations must have unique numeric versions")

    with closing(connect(path)) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations(
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        applied = {
            row[0]: (row[1], row[2])
            for row in connection.execute(
                "SELECT version, name, sha256 FROM schema_migrations ORDER BY version"
            )
        }
        known = {version: (name, sha256) for version, name, sha256, _ in entries}
        unknown = sorted(set(applied) - set(known))
        if unknown:
            raise MigrationError(f"database schema is newer than this program: {unknown[-1]}")
        for version, recorded in applied.items():
            if recorded != known[version]:
                raise MigrationError(f"migration checksum mismatch: {recorded[0]}")

        for version, name, sha256, migration in entries:
            if version in applied:
                continue
            applied_at = datetime.now(timezone.utc).isoformat()
            insert = (
                "INSERT INTO schema_migrations(version, name, sha256, applied_at) VALUES "
                f"({_quote(connection, version)}, {_quote(connection, name)}, "
                f"{_quote(connection, sha256)}, {_quote(connection, applied_at)});"
            )
            try:
                connection.executescript(
                    f"BEGIN IMMEDIATE;\n{migration.read_text(encoding='utf-8')}\n{insert}\nCOMMIT;"
                )
            except sqlite3.Error as error:
                connection.rollback()
                raise MigrationError(f"migration failed: {name}: {error}") from error


def migrate(path: Path, migrations: Path | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _advisory_lock(path.with_name(f".{path.name}.migrate.lock"), nonblocking=False):
        _migrate_locked(path, migrations)


def _identifier_type(identifier: str) -> str:
    if not isinstance(identifier, str):
        raise BusinessRuleError("identifier must be a string")
    if PUBLICATION_NUMBER.fullmatch(identifier):
        return "publication"
    if APPLICATION_NUMBER.fullmatch(identifier):
        return "application"
    raise BusinessRuleError(f"identifier is not an exact canonical CN number: {identifier}")


def _workspace_root(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise BusinessRuleError("workspace root must not be a symlink")
    return path.resolve(strict=True)


def resolve_case(workspace_root: Path, identifier: str) -> tuple[str, Path] | None:
    if not isinstance(identifier, str) or not identifier:
        return None
    if not workspace_root.exists():
        return None
    if workspace_root.is_symlink() or not workspace_root.is_dir():
        raise BusinessRuleError("workspace root must be a real directory")
    root = workspace_root.resolve(strict=True)
    matches: list[tuple[str, Path]] = []
    for database in sorted(root.glob("*/workflow.sqlite")):
        if database.is_symlink() or database.parent.is_symlink():
            raise BusinessRuleError(f"case database path must not be a symlink: {database}")
        migrate(database)
        try:
            with closing(sqlite3.connect(database)) as connection:
                rows = connection.execute(
                    """
                    SELECT case_id FROM cases WHERE case_id = ?
                    UNION
                    SELECT case_id FROM case_aliases WHERE alias = ?
                    """,
                    (identifier, identifier),
                ).fetchall()
        except sqlite3.Error as error:
            raise BusinessRuleError(f"cannot inspect case database: {database}") from error
        for (case_id,) in rows:
            if database.parent.name != case_id:
                raise BusinessRuleError(f"case_id does not match workspace directory: {database}")
            matches.append((case_id, database.parent))
    unique = {(case_id, workspace) for case_id, workspace in matches}
    if len(unique) > 1:
        raise BusinessRuleError(f"identifier resolves to multiple cases: {identifier}")
    return next(iter(unique)) if unique else None


def create_case(
    workspace_root: Path,
    case_id: str,
    original_input: str,
    aliases: Sequence[str] = (),
) -> dict:
    _identifier_type(case_id)
    if (
        not isinstance(original_input, str)
        or not original_input
        or len(original_input) > 128
        or "\n" in original_input
        or "\r" in original_input
    ):
        raise BusinessRuleError("original_input must be one bounded identifier")
    identifiers = tuple(dict.fromkeys((case_id, *aliases)))
    alias_types = {identifier: _identifier_type(identifier) for identifier in identifiers}
    if alias_types[case_id] == "application" and "publication" in alias_types.values():
        raise BusinessRuleError("publication number must be the canonical case_id when available")
    root = _workspace_root(workspace_root)
    # This lock serializes only the short scan-and-register metadata section; runners remain case-local.
    with _advisory_lock(root / ".case-registration.lock", nonblocking=False):
        existing = {
            match for identifier in identifiers if (match := resolve_case(root, identifier))
        }
        if len(existing) > 1 or (existing and next(iter(existing))[0] != case_id):
            raise BusinessRuleError("case identifiers already belong to another canonical case")

        case_workspace = root / case_id
        if not existing and case_workspace.exists():
            raise BusinessRuleError(f"case workspace already exists without a registered case: {case_id}")
        with case_lock(case_workspace):
            database = case_workspace / "workflow.sqlite"
            migrate(database)
            with transaction(database) as connection:
                row = connection.execute(
                    "SELECT case_id FROM cases WHERE case_id = ?", (case_id,)
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO cases(case_id, original_input) VALUES (?, ?)",
                        (case_id, original_input),
                    )
                for identifier, alias_type in alias_types.items():
                    if connection.execute(
                        "SELECT 1 FROM case_aliases WHERE case_id = ? AND alias = ?",
                        (case_id, identifier),
                    ).fetchone() is None:
                        connection.execute(
                            """
                            INSERT INTO case_aliases(case_id, alias, alias_type, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (case_id, identifier, alias_type, _now()),
                        )
    return case_status(root, case_id)


def case_status(workspace_root: Path, identifier: str) -> dict:
    resolved = resolve_case(workspace_root, identifier)
    if resolved is None:
        raise CaseNotFoundError(f"case not found: {identifier}")
    case_id, case_workspace = resolved
    with closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
        connection.row_factory = sqlite3.Row
        case = connection.execute(
            "SELECT case_id, status, phase, original_input, created_at FROM cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        aliases = [
            dict(row)
            for row in connection.execute(
                "SELECT alias, alias_type FROM case_aliases WHERE case_id = ? ORDER BY alias",
                (case_id,),
            )
        ]
    if case is None:
        raise CaseNotFoundError(f"case not found: {identifier}")
    return {**dict(case), "aliases": aliases}


def create_task(database: Path, case_id: str, task_key: str, role: str) -> None:
    if not task_key or not role:
        raise BusinessRuleError("task_key and role are required")
    with transaction(database) as connection:
        connection.execute(
            "INSERT INTO tasks(case_id, task_key, role, created_at) VALUES (?, ?, ?, ?)",
            (case_id, task_key, role, _now()),
        )


def record_route_snapshot(
    database: Path,
    case_id: str,
    task_key: str,
    execution_version: int,
    *,
    primary_provider: str,
    primary_protocol: str,
    primary_model: str,
    config_sha256: str,
    fallback_provider: str | None = None,
    fallback_protocol: str | None = None,
    fallback_model: str | None = None,
    candidates: Sequence[Mapping[str, object]] | None = None,
) -> None:
    primary = (primary_provider, primary_protocol, primary_model)
    fallback = (fallback_provider, fallback_protocol, fallback_model)
    if execution_version < 1 or not all(primary) or primary_protocol not in PROTOCOLS:
        raise BusinessRuleError("invalid primary route snapshot")
    if any(fallback) and (not all(fallback) or fallback_protocol not in PROTOCOLS):
        raise BusinessRuleError("fallback route snapshot must be complete")
    if not SHA256.fullmatch(config_sha256):
        raise BusinessRuleError("config_sha256 must be a lowercase SHA-256")
    if candidates is None:
        legacy = [
            {
                "provider": primary_provider,
                "protocol": primary_protocol,
                "model_alias": primary_model,
                "model": primary_model,
                "kind": "chat",
                "tier": "legacy",
                "reasoning_effort_requested": "low",
                "reasoning_effort_applied": None,
                "effort_mode": "model_tier_only",
                "capabilities": [],
                "transport": "legacy",
                "compatibility_error": None,
            }
        ]
        if fallback_provider is not None:
            legacy.append(
                {
                    "provider": fallback_provider,
                    "protocol": fallback_protocol,
                    "model_alias": fallback_model,
                    "model": fallback_model,
                    "kind": "chat",
                    "tier": "legacy",
                    "reasoning_effort_requested": "low",
                    "reasoning_effort_applied": None,
                    "effort_mode": "model_tier_only",
                    "capabilities": [],
                    "transport": "legacy",
                    "compatibility_error": None,
                }
            )
        candidates = legacy
    required = {
        "provider", "protocol", "model_alias", "model", "kind", "tier",
        "reasoning_effort_requested", "reasoning_effort_applied", "effort_mode",
        "capabilities", "transport", "compatibility_error",
    }
    normalized = []
    for position, candidate in enumerate(candidates, 1):
        if not required <= set(candidate):
            raise BusinessRuleError("route candidate fields are invalid")
        values = tuple(
            candidate[field]
            for field in (
                "provider", "protocol", "model_alias", "kind", "tier",
                "reasoning_effort_requested", "effort_mode", "transport",
            )
        )
        capabilities = candidate["capabilities"]
        model = candidate["model"]
        compatibility_error = candidate["compatibility_error"]
        applied = candidate["reasoning_effort_applied"]
        api_profile = candidate.get("api_profile", "")
        request_options = _safe_request_options(candidate.get("request_options", {}))
        if (
            not all(isinstance(value, str) and value for value in values)
            or (model is not None and (not isinstance(model, str) or not model))
            or (not isinstance(api_profile, str))
            or candidate["protocol"] not in PROTOCOLS
            or candidate["reasoning_effort_requested"] not in {"low", "medium", "high", "max"}
            or applied not in {None, "low", "medium", "high", "max"}
            or candidate["effort_mode"] not in {"api_parameter", "model_tier_only"}
            or (candidate["effort_mode"] == "api_parameter") != (applied is not None)
            or not isinstance(capabilities, list)
            or not all(isinstance(value, str) and value for value in capabilities)
            or compatibility_error not in {
                None, "model_alias_unavailable", "adapter_unwired",
            }
            or (compatibility_error == "model_alias_unavailable") != (model is None)
        ):
            raise BusinessRuleError("route candidate is invalid")
        normalized.append((
            position, candidate["provider"], candidate["protocol"],
            candidate["model_alias"], candidate["model"], candidate["kind"],
            candidate["tier"], candidate["reasoning_effort_requested"],
            applied, candidate["effort_mode"],
            json.dumps(capabilities, ensure_ascii=False, separators=(",", ":")),
            candidate["transport"], compatibility_error, api_profile,
            json.dumps(request_options, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ))
    if not normalized:
        raise BusinessRuleError("route candidates must be non-empty")
    if (
        normalized[0][1], normalized[0][2], normalized[0][4] or normalized[0][3]
    ) != primary:
        raise BusinessRuleError("primary route does not match first candidate")
    if fallback_provider is not None and (
        len(normalized) < 2
        or (
            normalized[1][1], normalized[1][2], normalized[1][4] or normalized[1][3]
        ) != fallback
    ):
        raise BusinessRuleError("fallback route does not match second candidate")
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO route_snapshots(
                case_id, task_key, execution_version,
                primary_provider, primary_protocol, primary_model,
                fallback_provider, fallback_protocol, fallback_model,
                config_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id, task_key, execution_version,
                primary_provider, primary_protocol, primary_model,
                fallback_provider, fallback_protocol, fallback_model,
                config_sha256, _now(),
            ),
        )
        connection.executemany(
            """
            INSERT INTO route_candidates(
                case_id, task_key, execution_version, position, provider, protocol,
                model_alias, model, kind, tier, reasoning_effort_requested,
                reasoning_effort_applied, effort_mode, capabilities_json,
                transport, compatibility_error, api_profile, request_options_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (case_id, task_key, execution_version, *candidate)
                for candidate in normalized
            ],
        )


def _require_case_database(database: Path, case_workspace: Path, case_id: str) -> None:
    expected = (case_workspace / "workflow.sqlite").resolve(strict=True)
    if database.resolve(strict=True) != expected or case_workspace.name != case_id:
        raise BusinessRuleError("database, workspace, and case_id do not match")


def create_running_attempt(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    execution_version: int,
    attempt_dir: str,
    *,
    capacity_acquired: bool,
    execution_mode: str = "run",
    source_attempt_id: str | None = None,
    candidate_position: int = 1,
) -> None:
    if capacity_acquired is not True:
        raise BusinessRuleError("capacity must be acquired before creating an attempt")
    if (execution_mode == "run") != (source_attempt_id is None) or execution_mode not in {"run", "reuse"}:
        raise BusinessRuleError("reuse attempts require one source_attempt_id")
    if candidate_position < 1:
        raise BusinessRuleError("candidate_position must be positive")
    _require_case_database(database, case_workspace, case_id)
    relative_attempt_dir = relative_path(attempt_dir)
    if relative_attempt_dir.parts[0] != "attempts":
        raise BusinessRuleError("attempt_dir must be inside attempts/")
    directory = secure_path(case_workspace, relative_attempt_dir, must_exist=True)
    if not directory.is_dir():
        raise BusinessRuleError("attempt_dir must be an existing directory")
    try:
        with transaction(database) as connection:
            if connection.execute(
                "SELECT 1 FROM attempts WHERE case_id = ? AND task_key = ? AND status = 'running'",
                (case_id, task_key),
            ).fetchone():
                raise BusinessRuleError("task already has a running attempt")
            connection.execute(
                """
                INSERT INTO attempts(
                    case_id, task_key, attempt_id, execution_version,
                    attempt_dir, status, execution_mode, source_attempt_id, started_at,
                    candidate_position
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    case_id, task_key, attempt_id, execution_version,
                    relative_attempt_dir.as_posix(), execution_mode, source_attempt_id, _now(),
                    candidate_position,
                ),
            )
    except sqlite3.IntegrityError as error:
        raise BusinessRuleError("cannot create running attempt") from error


def terminate_attempt(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    status: str,
    *,
    error_class: str | None = None,
) -> None:
    if status not in TERMINAL_ATTEMPT_STATUSES:
        raise BusinessRuleError(f"invalid terminal attempt status: {status}")
    if error_class is not None and not ERROR_CLASS.fullmatch(error_class):
        raise BusinessRuleError("error_class must be a bounded machine code")
    with transaction(database) as connection:
        current = connection.execute(
            "SELECT status FROM attempts WHERE case_id = ? AND task_key = ? AND attempt_id = ?",
            (case_id, task_key, attempt_id),
        ).fetchone()
        if current is None:
            raise BusinessRuleError("attempt not found")
        if current[0] != "running":
            raise BusinessRuleError("terminal attempt is immutable")
        connection.execute(
            """
            UPDATE attempts SET status = ?, finished_at = ?, error_class = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (status, _now(), error_class, case_id, task_key, attempt_id),
        )


def register_artifact(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    temporary_path: str,
    final_path: str,
    kind: str,
    expected_sha256: str,
) -> dict:
    _require_case_database(database, case_workspace, case_id)
    if not kind or len(kind) > 64 or not re.fullmatch(r"[a-z][a-z0-9_]*", kind):
        raise BusinessRuleError("artifact kind must be a bounded machine code")
    with closing(connect(database)) as connection:
        attempt = connection.execute(
            """
            SELECT attempt_dir, status FROM attempts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()
    if attempt is None or attempt[1] != "running":
        raise BusinessRuleError("artifacts can only be committed by a running attempt")

    relative, sha256, size = commit_file(
        case_workspace, attempt[0], temporary_path, final_path, expected_sha256
    )
    with transaction(database) as connection:
        current = connection.execute(
            """
            SELECT attempt_dir, status FROM attempts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()
        if current != attempt or current[1] != "running":
            raise BusinessRuleError("attempt changed before artifact registration")
        actual_sha256, actual_size = sha256_file(
            secure_path(case_workspace, relative, must_exist=True)
        )
        if (actual_sha256, actual_size) != (sha256, size):
            raise ArtifactError("artifact changed before database registration")
        connection.execute(
            """
            INSERT INTO artifacts(
                case_id, task_key, attempt_id, relative_path, kind,
                sha256, size_bytes, validation_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'passed', ?)
            """,
            (case_id, task_key, attempt_id, relative, kind, sha256, size, _now()),
        )
    return {"relative_path": relative, "sha256": sha256, "size_bytes": size}


def register_root_artifact(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    temporary_path: str,
    final_path: str,
    kind: str,
    expected_sha256: str,
) -> dict:
    """Commit one explicitly allowed root-level artifact for a running attempt."""
    _require_case_database(database, case_workspace, case_id)
    if not kind or len(kind) > 64 or not re.fullmatch(r"[a-z][a-z0-9_]*", kind):
        raise BusinessRuleError("artifact kind must be a bounded machine code")
    relative_temporary = relative_path(temporary_path)
    relative_final = relative_path(final_path)
    with closing(connect(database)) as connection:
        attempt = connection.execute(
            """
            SELECT attempt_dir, status FROM attempts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()
    if attempt is None or attempt[1] != "running":
        raise BusinessRuleError("artifacts can only be committed by a running attempt")
    if not relative_temporary.is_relative_to(relative_path(attempt[0])):
        raise ArtifactError("temporary root artifact must start inside the attempt directory")
    if len(relative_final.parts) != 1:
        raise ArtifactError("root artifact must be a direct child of the case workspace")
    source = secure_path(case_workspace, relative_temporary, must_exist=True)
    destination = secure_path(case_workspace, relative_final, must_exist=False)
    if not source.is_file():
        raise ArtifactError("temporary root artifact must be a regular file")
    if destination.exists():
        raise ArtifactError("root artifact already exists")
    actual_sha256, _ = sha256_file(source)
    if actual_sha256 != expected_sha256:
        raise ArtifactError("artifact SHA-256 mismatch before commit")
    os.replace(source, destination)
    committed_sha256, size = sha256_file(secure_path(case_workspace, relative_final, must_exist=True))
    if committed_sha256 != expected_sha256:
        raise ArtifactError("artifact SHA-256 mismatch after commit")
    with transaction(database) as connection:
        current = connection.execute(
            """
            SELECT attempt_dir, status FROM attempts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()
        if current != attempt or current[1] != "running":
            raise BusinessRuleError("attempt changed before root artifact registration")
        connection.execute(
            """
            INSERT INTO artifacts(
                case_id, task_key, attempt_id, relative_path, kind,
                sha256, size_bytes, validation_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'passed', ?)
            """,
            (case_id, task_key, attempt_id, relative_final.as_posix(), kind,
             committed_sha256, size, _now()),
        )
    return {
        "relative_path": relative_final.as_posix(),
        "sha256": committed_sha256,
        "size_bytes": size,
    }


def _validate_selected_artifact(
    connection: sqlite3.Connection,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    artifact_path: str,
    artifact_sha256: str,
    *,
    allow_report_root: bool = False,
) -> None:
    row = connection.execute(
        """
        SELECT a.status, a.attempt_dir, f.sha256, f.size_bytes, f.validation_status
        FROM attempts AS a
        JOIN artifacts AS f USING(case_id, task_key, attempt_id)
        WHERE a.case_id = ? AND a.task_key = ? AND a.attempt_id = ?
          AND f.relative_path = ?
        """,
        (case_id, task_key, attempt_id, artifact_path),
    ).fetchone()
    if row is None or row[0] not in {"completed", "partial"} or row[4] != "passed":
        raise BusinessRuleError("selection requires a validated terminal attempt artifact")
    inside_attempt = relative_path(artifact_path).is_relative_to(relative_path(row[1]))
    root_report = allow_report_root and re.fullmatch(
        r"report_attempt_[0-9]{3,}\.md", artifact_path
    )
    if not inside_attempt and not root_report:
        raise BusinessRuleError("selected artifact is outside the attempt directory")
    actual_sha256, actual_size = sha256_file(
        secure_path(case_workspace, artifact_path, must_exist=True)
    )
    if artifact_sha256 != row[2] or (actual_sha256, actual_size) != (row[2], row[3]):
        raise BusinessRuleError("selected artifact hash does not match the registered file")


def _current_selection_row(
    connection: sqlite3.Connection,
    case_id: str,
    task_key: str,
) -> sqlite3.Row | tuple | None:
    return connection.execute(
        """
        SELECT action, attempt_id, artifact_path, artifact_sha256
        FROM task_selections
        WHERE case_id = ? AND task_key = ?
        ORDER BY selection_seq DESC LIMIT 1
        """,
        (case_id, task_key),
    ).fetchone()


def select_attempt(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    artifact_path: str,
    artifact_sha256: str,
    *,
    actor: str,
    expected_role: str,
    required_task_keys: Sequence[str] = (),
) -> int:
    _require_case_database(database, case_workspace, case_id)
    if actor not in {"coordinator", "user"}:
        raise BusinessRuleError("only coordinator or user can select an attempt")
    if not SHA256.fullmatch(artifact_sha256):
        raise BusinessRuleError("artifact_sha256 must be a lowercase SHA-256")
    relative = relative_path(artifact_path).as_posix()
    with transaction(database) as connection:
        task = connection.execute(
            "SELECT role FROM tasks WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchone()
        if task is None or task[0] != expected_role:
            raise BusinessRuleError("attempt role does not match the task role")
        _validate_selected_artifact(
            connection, case_workspace, case_id, task_key,
            attempt_id, relative, artifact_sha256, allow_report_root=task[0] == "report",
        )
        for required_task_key in dict.fromkeys(required_task_keys):
            current = _current_selection_row(connection, case_id, required_task_key)
            if current is None or current[0] != "select":
                raise BusinessRuleError(f"required task is not selected: {required_task_key}")
            _validate_selected_artifact(
                connection, case_workspace, case_id, required_task_key,
                current[1], current[2], current[3],
            )
        selection_seq = connection.execute(
            """
            SELECT COALESCE(MAX(selection_seq), 0) + 1 FROM task_selections
            WHERE case_id = ? AND task_key = ?
            """,
            (case_id, task_key),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO task_selections(
                case_id, task_key, selection_seq, action,
                attempt_id, artifact_path, artifact_sha256, actor, created_at
            ) VALUES (?, ?, ?, 'select', ?, ?, ?, ?, ?)
            """,
            (
                case_id, task_key, selection_seq, attempt_id,
                relative, artifact_sha256, actor, _now(),
            ),
        )
    return selection_seq


def select_and_complete_case(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    artifact_path: str,
    artifact_sha256: str,
    *,
    required_task_keys: Sequence[str] = (),
    expected_selections: Mapping[str, Mapping[str, object]] | None = None,
    phase: str = "report_selected",
) -> int:
    """Select the final Report and complete the case in one validated transaction."""
    _require_case_database(database, case_workspace, case_id)
    if task_key != "report":
        raise BusinessRuleError("only the Report can complete a case")
    if not SHA256.fullmatch(artifact_sha256):
        raise BusinessRuleError("artifact_sha256 must be a lowercase SHA-256")
    relative = relative_path(artifact_path).as_posix()
    expected_selections = expected_selections or {}
    with transaction(database) as connection:
        task = connection.execute(
            "SELECT role FROM tasks WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchone()
        if task != ("report",):
            raise BusinessRuleError("Report task is not registered")
        _validate_selected_artifact(
            connection, case_workspace, case_id, task_key,
            attempt_id, relative, artifact_sha256, allow_report_root=True,
        )
        for required_task_key in dict.fromkeys(required_task_keys):
            current = _current_selection_row(connection, case_id, required_task_key)
            if current is None or current[0] != "select":
                raise BusinessRuleError(f"required task is not selected: {required_task_key}")
            expected = expected_selections.get(required_task_key)
            if expected is not None and any(
                current[index] != expected.get(field)
                for index, field in ((1, "attempt_id"), (2, "artifact_path"), (3, "artifact_sha256"))
            ):
                raise BusinessRuleError(f"required task changed: {required_task_key}")
            _validate_selected_artifact(
                connection, case_workspace, case_id, required_task_key,
                current[1], current[2], current[3],
            )
        current_report = _current_selection_row(connection, case_id, task_key)
        same_report = current_report is not None and current_report[0] == "select" and all(
            current_report[index] == value
            for index, value in ((1, attempt_id), (2, relative), (3, artifact_sha256))
        )
        if not same_report:
            selection_seq = connection.execute(
                """
                SELECT COALESCE(MAX(selection_seq), 0) + 1 FROM task_selections
                WHERE case_id = ? AND task_key = ?
                """,
                (case_id, task_key),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO task_selections(
                    case_id, task_key, selection_seq, action,
                    attempt_id, artifact_path, artifact_sha256, actor, created_at
                ) VALUES (?, ?, ?, 'select', ?, ?, ?, 'coordinator', ?)
                """,
                (
                    case_id, task_key, selection_seq, attempt_id,
                    relative, artifact_sha256, _now(),
                ),
            )
        else:
            selection_seq = connection.execute(
                """
                SELECT selection_seq FROM task_selections
                WHERE case_id = ? AND task_key = ? AND action = 'select'
                ORDER BY selection_seq DESC LIMIT 1
                """,
                (case_id, task_key),
            ).fetchone()[0]
        connection.execute(
            "UPDATE cases SET status = 'completed', phase = ? WHERE case_id = ?",
            (phase, case_id),
        )
    return selection_seq


def clear_selection(database: Path, case_id: str, task_key: str, *, actor: str) -> int:
    if actor not in {"coordinator", "user"}:
        raise BusinessRuleError("only coordinator or user can clear a selection")
    with transaction(database) as connection:
        current = _current_selection_row(connection, case_id, task_key)
        if current is None or current[0] != "select":
            raise BusinessRuleError("task has no current selection to clear")
        selection_seq = connection.execute(
            """
            SELECT MAX(selection_seq) + 1 FROM task_selections
            WHERE case_id = ? AND task_key = ?
            """,
            (case_id, task_key),
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO task_selections(
                case_id, task_key, selection_seq, action, actor, created_at
            ) VALUES (?, ?, ?, 'clear', ?, ?)
            """,
            (case_id, task_key, selection_seq, actor, _now()),
        )
    return selection_seq


def current_selection(database: Path, case_id: str, task_key: str) -> dict | None:
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT selection_seq, action, attempt_id, artifact_path, artifact_sha256, actor
            FROM task_selections
            WHERE case_id = ? AND task_key = ?
            ORDER BY selection_seq DESC LIMIT 1
            """,
            (case_id, task_key),
        ).fetchone()
    return None if row is None or row["action"] == "clear" else dict(row)

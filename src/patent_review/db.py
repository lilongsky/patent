import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


MIGRATION_NAME = re.compile(r"^(\d+)_([a-z0-9_]+)\.sql$")


class MigrationError(RuntimeError):
    pass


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


def _quote(connection: sqlite3.Connection, value: object) -> str:
    return connection.execute("SELECT quote(?)", (value,)).fetchone()[0]


def migrate(path: Path, migrations: Path | None = None) -> None:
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

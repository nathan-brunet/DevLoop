"""Small, language-neutral deterministic database capability checks.

Only SQLite is implemented here.  The module never opens a project-provided
database and does not parse or execute project SQL.  It creates its own fresh
database below a caller-owned DevLoop temporary root and removes it afterwards.
"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


DATABASE_EVIDENCE_FORMAT = "devloop-sqlite-controls-v1"
MYSQL_EVIDENCE_FORMAT = "devloop-mysql-controls-v1"
_REPARSE_POINT = 0x0400
_ENVIRONMENT_TOKEN = object()
_FILE_CONTROLS = frozenset({
    "sqlite:available", "sqlite:foreign-keys", "sql:create-tables", "sql:insert-read-update",
    "sql:not-null", "sql:unique", "sql:foreign-key", "sql:transaction-rollback", "sql:delete",
    "sqlite:integrity-check", "sqlite:file-persistence",
})
_MEMORY_CONTROLS = _FILE_CONTROLS - {"sqlite:file-persistence"}
_MYSQL_CONTROLS = frozenset({
    "mysql:available", "sql:create-tables", "sql:insert-read-update", "sql:not-null", "sql:unique",
    "sql:foreign-key", "sql:transaction-rollback", "sql:delete", "mysql:reconnect-persistence",
    "mysql:validation-isolation",
})


class DatabaseEngine(StrEnum):
    NONE = "none"
    SQLITE = "sqlite"
    MYSQL = "mysql"


@dataclass(frozen=True, slots=True)
class DatabaseContract:
    """Immutable capability declaration, intentionally independent of PHP."""

    engine: DatabaseEngine
    implemented: bool
    supports_file_database: bool
    supports_memory_database: bool
    future_engines: frozenset[DatabaseEngine]


NO_DATABASE_CONTRACT = DatabaseContract(DatabaseEngine.NONE, True, False, False,
                                        frozenset({DatabaseEngine.SQLITE, DatabaseEngine.MYSQL}))
SQLITE_DATABASE_CONTRACT = DatabaseContract(DatabaseEngine.SQLITE, True, True, True,
                                            frozenset({DatabaseEngine.MYSQL}))
# MySQL is available only through the explicitly prepared, Docker-isolated
# capability service.  It is not a technical profile nor an application
# validator yet.
MYSQL_DATABASE_CONTRACT = DatabaseContract(DatabaseEngine.MYSQL, True, False, False, frozenset())


@dataclass(frozen=True, slots=True)
class SQLiteControlFailure:
    control: str
    message: str


@dataclass(frozen=True, slots=True)
class MySQLControlFailure:
    """A non-secret failure from DevLoop's fixed PDO MySQL fixture."""

    control: str
    message: str


@dataclass(frozen=True, slots=True)
class MySQLValidationEvidence:
    """Structured evidence produced by the trusted PDO MySQL fixture.

    Credentials, DSNs and container names intentionally have no place in this
    persistent representation.
    """

    format: str
    engine: DatabaseEngine
    controls_executed: int
    controls_passed: tuple[str, ...]
    controls_failed: tuple[MySQLControlFailure, ...]
    integrity_check: str | None

    @property
    def succeeded(self) -> bool:
        return mysql_evidence_is_coherent(self) and not self.controls_failed

    def as_dict(self) -> dict[str, object]:
        return {
            "format": self.format, "engine": self.engine, "controls_executed": self.controls_executed,
            "controls_passed": list(self.controls_passed),
            "controls_failed": [{"control": item.control, "message": item.message} for item in self.controls_failed],
            "integrity_check": self.integrity_check,
        }


@dataclass(frozen=True, slots=True)
class SQLiteValidationEvidence:
    """Structured evidence from DevLoop's fixed SQLite fixture."""

    format: str
    engine: DatabaseEngine
    mode: str
    controls_executed: int
    controls_passed: tuple[str, ...]
    controls_failed: tuple[SQLiteControlFailure, ...]
    integrity_check: str | None

    @property
    def succeeded(self) -> bool:
        return sqlite_evidence_is_coherent(self) and not self.controls_failed

    def as_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "engine": self.engine,
            "mode": self.mode,
            "controls_executed": self.controls_executed,
            "controls_passed": list(self.controls_passed),
            "controls_failed": [{"control": item.control, "message": item.message} for item in self.controls_failed],
            "integrity_check": self.integrity_check,
        }


class SQLiteValidationEnvironment(AbstractContextManager["SQLiteValidationEnvironment"]):
    """One fresh SQLite database under a controlled, non-linked directory."""

    def __init__(self, directory: Path | None, database_path: Path | None, *, memory: bool, _token: object | None = None) -> None:
        if _token is not _ENVIRONMENT_TOKEN:
            raise TypeError("Use SQLiteValidationEnvironment.file() or in_memory(); direct construction is not allowed.")
        self._directory = directory
        self._database_path = database_path
        self._memory = memory
        self._connections: list[sqlite3.Connection] = []
        self._closed = False
        self._owned_directory = directory

    @property
    def database_path(self) -> Path | None:
        return self._database_path

    @property
    def memory(self) -> bool:
        return self._memory

    @property
    def closed(self) -> bool:
        return self._closed

    @classmethod
    def file(cls, temporary_root: Path) -> "SQLiteValidationEnvironment":
        root = _controlled_root(temporary_root)
        directory = Path(tempfile.mkdtemp(prefix="devloop-sqlite-", dir=root))
        return cls(directory, directory / "validation.sqlite3", memory=False, _token=_ENVIRONMENT_TOKEN)

    @classmethod
    def in_memory(cls) -> "SQLiteValidationEnvironment":
        return cls(None, None, memory=True, _token=_ENVIRONMENT_TOKEN)

    def connect(self) -> sqlite3.Connection:
        if self._closed:
            raise ValueError("SQLite validation environment is closed.")
        if not self.memory:
            self._verify_owned_file()
        connection = sqlite3.connect(":memory:" if self.memory else str(self.database_path))
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            enabled = connection.execute("PRAGMA foreign_keys").fetchone()
            if enabled != (1,):
                raise sqlite3.DatabaseError("SQLite foreign key enforcement could not be enabled.")
        except BaseException:
            connection.close()
            raise
        self._connections.append(connection)
        return connection

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        failure: OSError | sqlite3.Error | None = None
        while self._connections:
            try:
                self._connections.pop().close()
            except (OSError, sqlite3.Error) as exc:
                failure = failure or exc
        try:
            # Delete only the exact directory allocated by mkdtemp, never a
            # base supplied by the caller or a mutable public path attribute.
            if self._owned_directory is not None and self._owned_directory.exists():
                self._verify_owned_file(allow_missing_database=True)
                shutil.rmtree(self._owned_directory)
        finally:
            self._directory = None
        if failure is not None:
            raise failure

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _verify_owned_file(self, *, allow_missing_database: bool = False) -> None:
        directory = self._owned_directory
        database = self._database_path
        if directory is None or database is None or directory.name.startswith("devloop-sqlite-") is False:
            raise ValueError("SQLite validation environment ownership is incoherent.")
        try:
            expected = directory / "validation.sqlite3"
            if database != expected or _has_unsafe_component(directory) or _has_unsafe_component(database):
                raise ValueError("SQLite validation database path is unsafe.")
            if not directory.is_dir() or directory.is_symlink():
                raise ValueError("SQLite validation directory is unavailable or unsafe.")
            if database.exists() and database.is_symlink():
                raise ValueError("SQLite validation database is a link.")
            if database.exists() and not database.is_file():
                raise ValueError("SQLite validation database is not a regular file.")
        except OSError as exc:
            raise ValueError("SQLite validation path inspection failed.") from exc


class SQLiteCapabilityValidator:
    """Run a fixed fixture of real SQL operations, never target SQL."""

    def validate(self, temporary_root: Path, *, memory: bool = False) -> SQLiteValidationEvidence:
        environment = SQLiteValidationEnvironment.in_memory() if memory else SQLiteValidationEnvironment.file(temporary_root)
        controls: list[str] = []
        try:
            connection = environment.connect()
            controls.append("sqlite:available")
            controls.append("sqlite:foreign-keys")
            connection.executescript("""
                CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE);
                CREATE TABLE entries (
                    id INTEGER PRIMARY KEY,
                    account_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES accounts(id)
                );
            """)
            controls.append("sql:create-tables")
            connection.execute("INSERT INTO accounts(email) VALUES (?)", ("fixture@example.test",))
            account_id = connection.execute("SELECT id FROM accounts WHERE email = ?", ("fixture@example.test",)).fetchone()[0]
            connection.execute("INSERT INTO entries(account_id, label) VALUES (?, ?)", (account_id, "initial"))
            connection.execute("UPDATE entries SET label = ? WHERE account_id = ?", ("updated", account_id))
            if connection.execute("SELECT label FROM entries WHERE account_id = ?", (account_id,)).fetchone() != ("updated",):
                raise sqlite3.DatabaseError("SQLite read/update fixture returned an unexpected value.")
            controls.append("sql:insert-read-update")
            _expects_integrity_error(lambda: connection.execute("INSERT INTO accounts(email) VALUES (?)", ("fixture@example.test",)), "UNIQUE")
            controls.append("sql:unique")
            _expects_integrity_error(lambda: connection.execute("INSERT INTO entries(account_id, label) VALUES (?, ?)", (account_id, None)), "NOT NULL")
            controls.append("sql:not-null")
            _expects_integrity_error(lambda: connection.execute("INSERT INTO entries(account_id, label) VALUES (?, ?)", (account_id + 1, "orphan")), "FOREIGN KEY")
            controls.append("sql:foreign-key")
            connection.commit()
            connection.execute("BEGIN")
            connection.execute("INSERT INTO entries(account_id, label) VALUES (?, ?)", (account_id, "rollback"))
            connection.execute("ROLLBACK")
            if connection.execute("SELECT COUNT(*) FROM entries WHERE label = 'rollback'").fetchone() != (0,):
                raise sqlite3.DatabaseError("SQLite transaction rollback did not remove the fixture row.")
            controls.append("sql:transaction-rollback")
            connection.execute("DELETE FROM entries WHERE account_id = ?", (account_id,))
            connection.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            if connection.execute("SELECT COUNT(*) FROM accounts WHERE id = ?", (account_id,)).fetchone() != (0,):
                raise sqlite3.DatabaseError("SQLite delete fixture did not remove its account.")
            controls.append("sql:delete")
            connection.execute("INSERT INTO accounts(email) VALUES (?)", ("persisted@example.test",))
            connection.commit()
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity != ("ok",):
                raise sqlite3.DatabaseError("SQLite integrity check failed.")
            controls.append("sqlite:integrity-check")
            if not memory:
                connection.close(); self._remove_connection(environment, connection)
                reopened = environment.connect()
                if reopened.execute("SELECT email FROM accounts").fetchone() != ("persisted@example.test",):
                    raise sqlite3.DatabaseError("SQLite file database did not persist its committed fixture data.")
                controls.append("sqlite:file-persistence")
            return SQLiteValidationEvidence(DATABASE_EVIDENCE_FORMAT, DatabaseEngine.SQLITE,
                                            "memory" if memory else "file", len(controls), tuple(controls), (), "ok")
        except (OSError, ValueError, sqlite3.Error) as exc:
            return SQLiteValidationEvidence(DATABASE_EVIDENCE_FORMAT, DatabaseEngine.SQLITE,
                                            "memory" if memory else "file", len(controls) + 1, tuple(controls),
                                            (SQLiteControlFailure("sqlite:execution", str(exc)),), None)
        finally:
            environment.close()

    @staticmethod
    def _remove_connection(environment: SQLiteValidationEnvironment, connection: sqlite3.Connection) -> None:
        environment._connections.remove(connection)


@dataclass(frozen=True, slots=True)
class LaravelSQLiteEnvironment:
    """Deterministic variables for a future isolated Laravel SQLite run."""

    variables: Mapping[str, str]


def laravel_sqlite_environment(environment: SQLiteValidationEnvironment) -> LaravelSQLiteEnvironment:
    """Build environment data from a still-owned DevLoop SQLite environment."""
    if environment.memory or environment.database_path is None or environment._directory is None:
        raise ValueError("Laravel SQLite configuration requires a DevLoop-created file database.")
    host_path = environment.database_path.resolve(strict=False)
    if (not host_path.is_absolute() or host_path.parent != environment._directory.resolve(strict=True) or
            _has_unsafe_component(host_path.parent) or _has_unsafe_component(host_path)):
        raise ValueError("Laravel SQLite database path is unsafe.")
    values = MappingProxyType({
        "APP_ENV": "testing",
        "APP_DEBUG": "false",
        "APP_KEY": "",
        "DB_CONNECTION": "sqlite",
        # This is the host-side path, useful only to the future snapshot
        # preparation.  A Linux container must receive a separately mapped
        # path; it must never reuse a Windows host path verbatim.
        "DEVLOOP_SQLITE_HOST_PATH": str(host_path),
        "DB_DATABASE": "/tmp/devloop-laravel/validation.sqlite3",
        "DB_FOREIGN_KEYS": "true",
        "DB_URL": "",
        "DATABASE_URL": "",
        "APP_CONFIG_CACHE": "/tmp/devloop-laravel-config.php",
        "APP_EVENTS_CACHE": "/tmp/devloop-laravel-events.php",
        "APP_PACKAGES_CACHE": "/tmp/devloop-laravel-packages.php",
        "APP_ROUTES_CACHE": "/tmp/devloop-laravel-routes.php",
        "APP_SERVICES_CACHE": "/tmp/devloop-laravel-services.php",
    })
    return LaravelSQLiteEnvironment(values)


@dataclass(frozen=True, slots=True)
class LaravelMySQLEnvironment:
    """Ephemeral Laravel MySQL variables; ``redacted`` is safe to persist."""

    variables: Mapping[str, str] = field(repr=False)

    def redacted(self) -> Mapping[str, str]:
        return MappingProxyType({
            key: "[redacted]" if key == "DB_PASSWORD" else value
            for key, value in self.variables.items()
        })

    def __repr__(self) -> str:
        return f"LaravelMySQLEnvironment(variables={dict(self.redacted())!r})"


def laravel_mysql_environment(*, database: str, username: str, password: str,
                              host: str = "mysql", port: int = 3306) -> LaravelMySQLEnvironment:
    """Return only DevLoop-generated MySQL settings for a future Docker run."""
    if (not _safe_mysql_identifier(database) or not _safe_mysql_identifier(username) or
            not password or host != "mysql" or port != 3306):
        raise ValueError("Laravel MySQL configuration is invalid.")
    return LaravelMySQLEnvironment(MappingProxyType({
        "APP_ENV": "testing", "APP_DEBUG": "false", "APP_KEY": "",
        "DB_CONNECTION": "mysql", "DB_HOST": host, "DB_PORT": str(port),
        "DB_DATABASE": database, "DB_USERNAME": username, "DB_PASSWORD": password,
        "DB_URL": "", "DATABASE_URL": "", "APP_CONFIG_CACHE": "/tmp/devloop-laravel-config.php",
        "APP_EVENTS_CACHE": "/tmp/devloop-laravel-events.php",
        "APP_PACKAGES_CACHE": "/tmp/devloop-laravel-packages.php",
        "APP_ROUTES_CACHE": "/tmp/devloop-laravel-routes.php",
        "APP_SERVICES_CACHE": "/tmp/devloop-laravel-services.php",
    }))


def _expects_integrity_error(operation: object, expected_fragment: str) -> None:
    try:
        operation()  # type: ignore[operator]
    except sqlite3.IntegrityError as exc:
        if expected_fragment.casefold() in str(exc).casefold():
            return
        raise sqlite3.DatabaseError(f"SQLite raised an unexpected integrity error: {exc}.") from exc
    raise sqlite3.DatabaseError("Expected SQLite integrity constraint was not enforced.")


def sqlite_evidence_is_coherent(evidence: SQLiteValidationEvidence) -> bool:
    if (evidence.format != DATABASE_EVIDENCE_FORMAT or evidence.engine is not DatabaseEngine.SQLITE or
            evidence.mode not in {"file", "memory"} or evidence.controls_executed <= 0):
        return False
    passed = evidence.controls_passed
    failed = evidence.controls_failed
    required = _FILE_CONTROLS if evidence.mode == "file" else _MEMORY_CONTROLS
    if len(passed) + len(failed) != evidence.controls_executed or len(passed) != len(set(passed)):
        return False
    if any(not control or not isinstance(control, str) for control in passed):
        return False
    if failed:
        return all(item.control and item.message for item in failed)
    return required == frozenset(passed) and evidence.integrity_check == "ok"


def mysql_evidence_is_coherent(evidence: MySQLValidationEvidence) -> bool:
    """Reject incomplete or secret-bearing MySQL capability evidence."""
    if (not isinstance(evidence.format, str) or evidence.format != MYSQL_EVIDENCE_FORMAT or
            evidence.engine is not DatabaseEngine.MYSQL or not isinstance(evidence.controls_executed, int) or
            isinstance(evidence.controls_executed, bool) or evidence.controls_executed <= 0 or
            evidence.integrity_check not in {"ok", None} or not isinstance(evidence.controls_passed, tuple) or
            not isinstance(evidence.controls_failed, tuple)):
        return False
    passed, failed = evidence.controls_passed, evidence.controls_failed
    if len(passed) + len(failed) != evidence.controls_executed or len(passed) != len(set(passed)):
        return False
    if any(not isinstance(item, str) or not item or item not in _MYSQL_CONTROLS for item in passed):
        return False
    if failed:
        return all(isinstance(item, MySQLControlFailure) and item.control and item.message and
                   not _looks_like_secret(item.message) for item in failed)
    return frozenset(passed) == _MYSQL_CONTROLS and evidence.integrity_check == "ok"


def _safe_mysql_identifier(value: str) -> bool:
    return bool(value) and value.replace("_", "").isalnum() and value[0].isalpha() and len(value) <= 64


def _looks_like_secret(value: str) -> bool:
    lowered = value.casefold()
    return (any(marker in lowered for marker in ("password=", "mysql_password", "db_password", "pwd=")) or
            bool(re.search(r"://[^\s:/]+:[^\s@]+@", value)))


def _controlled_root(value: Path) -> Path:
    root = Path(value)
    if not root.is_absolute() or not root.is_dir() or _has_unsafe_component(root):
        raise ValueError("SQLite temporary root must be an existing approved real directory.")
    return root.resolve(strict=True)


def _has_unsafe_component(path: Path) -> bool:
    absolute = path if path.is_absolute() else Path.cwd() / path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            metadata = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(metadata.st_mode) or bool(getattr(metadata, "st_file_attributes", 0) & _REPARSE_POINT):
            return True
    return False

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fieldops.config import ASSETS


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid() -> str:
    return uuid4().hex


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class _HybridRow(dict):
    """PostgreSQL row with the name and numeric access supported by sqlite3.Row."""

    def __getitem__(self, key):
        if isinstance(key, int):
            key = tuple(self.keys())[key]
        return super().__getitem__(key)


def _postgres_row_factory(cursor):
    if cursor.description is None:
        return lambda values: values
    names = [column.name for column in cursor.description]
    return lambda values: _HybridRow(zip(names, values))


def _postgres_sql(statement):
    """Translate the small SQLite SQL subset shared by the application."""
    if re.match(r"\s*INSERT\s+OR\s+IGNORE\s+INTO\b", statement, re.IGNORECASE):
        statement = re.sub(
            r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", statement,
            count=1, flags=re.IGNORECASE,
        )
        statement = statement.rstrip()
        semicolon = statement.endswith(";")
        if semicolon:
            statement = statement[:-1].rstrip()
        returning = re.search(r"\bRETURNING\b", statement, re.IGNORECASE)
        if returning:
            statement = (
                statement[:returning.start()].rstrip()
                + " ON CONFLICT DO NOTHING "
                + statement[returning.start():]
            )
        else:
            statement += " ON CONFLICT DO NOTHING"
        if semicolon:
            statement += ";"

    # Replace SQLite's qmark parameters while leaving quoted SQL text intact.
    result = []
    quote = None
    i = 0
    while i < len(statement):
        char = statement[i]
        if quote:
            result.append(char)
            if char == quote:
                if i + 1 < len(statement) and statement[i + 1] == quote:
                    result.append(statement[i + 1])
                    i += 1
                else:
                    quote = None
        elif char in "'\"":
            quote = char
            result.append(char)
        elif char == "?":
            result.append("%s")
        elif char == "%":
            # Psycopg uses percent formatting even in quoted SQL literals.
            result.append("%%")
        else:
            result.append(char)
        i += 1
    return "".join(result)


class PostgresConnection:
    """Connection facade retaining the sqlite-style methods used by the app."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, statement, parameters=()):
        return self._connection.execute(_postgres_sql(statement), parameters)

    def commit(self):
        return self._connection.commit()

    def rollback(self):
        return self._connection.rollback()

    def close(self):
        return self._connection.close()

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


class Database:
    def __init__(self, path: Path, database_url: str = ""):
        self.path = path
        self.database_url = database_url.strip()
        if self.database_url:
            self.path = None
            self._initialize_postgres()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY)")
            for migration in sorted((ASSETS / "migrations").glob("*.sql")):
                if not c.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=?", (migration.name,)
                ).fetchone():
                    try:
                        # DDL and migration marker commit together, including on a failed migration.
                        script = "BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8")
                        script += "\nINSERT INTO schema_migrations VALUES ('" + migration.name + "');\nCOMMIT;"
                        c.executescript(script)
                    except Exception:
                        c.rollback()
                        raise

    def _initialize_postgres(self):
        # Keep one baseline per database engine because their DDL differs.
        migration_dir = Path(__file__).resolve().parent / "postgres_migrations"
        with self.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY)")
        for migration in sorted(migration_dir.glob("*.sql")):
            with self.connect() as c:
                if c.execute("SELECT 1 FROM schema_migrations WHERE version=?", (migration.name,)).fetchone():
                    continue
                for statement in migration.read_text(encoding="utf-8").split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute("INSERT INTO schema_migrations(version) VALUES (?)", (migration.name,))

    def connect(self):
        if self.database_url:
            try:
                import psycopg
            except ImportError as exc:
                raise RuntimeError(
                    "DATABASE_URL is set, but psycopg is not installed; install requirements.lock"
                ) from exc
            connection = psycopg.connect(
                self.database_url, row_factory=_postgres_row_factory, connect_timeout=10
            )
            return PostgresConnection(connection)
        c = sqlite3.connect(self.path, timeout=35, factory=Connection)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=35000")
        return c

    @contextmanager
    def transaction(self):
        c = self.connect()
        try:
            c.execute("BEGIN" if self.database_url else "BEGIN IMMEDIATE")
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

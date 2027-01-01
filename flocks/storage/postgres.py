"""PostgreSQL implementation of the async cursor subset used by Flocks stores.

Use psycopg's thread-safe synchronous connection off the event loop (including
Windows Proactor loops). Persistent readers use autocommit, transactional
writers are serialized by the same store locks as SQLite.
"""

import asyncio
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flocks import db_backend


def enabled():
    state = db_backend.installed()
    choice = state.choice if state else db_backend.backend_choice()
    return choice.backend in {"postgresql", "postgres", "pg"} and not (state and state.provider)


def connection_string():
    direct = os.getenv(db_backend.DSN_ENV, "").strip()
    file = os.getenv(db_backend.DSN_FILE_ENV, "").strip()
    if direct and file:
        raise db_backend.BackendConfigurationError("Set only one of FLOCKS_DB_DSN and FLOCKS_DB_DSN_FILE")
    if not direct:
        state = db_backend.installed()
        file = file or (state.choice.dsn_file if state else None)
        if file:
            direct = Path(file).read_text(encoding="utf-8-sig").strip()
    if not direct.startswith(("postgresql://", "postgres://")):
        raise db_backend.BackendConfigurationError("PostgreSQL requires a postgresql:// DSN or DSN file")
    return direct


# Only the application's known INSERT OR REPLACE statements are accepted.
_KEYS = {
    "storage": "key",
    "workflow_kv": "key",
    "workflow_stats": "workflow_id",
    "workflow_configs": "workflow_id, kind",
    "workflow_execution_steps": "exec_id, step_index",
    "workflow_executions": "id",
    "memory_files": "scope, scope_id, path",
    "memory_chunks": "id",
    "memory_embedding_cache": "text_hash, provider, model",
    "memory_fts": "chunk_id",
    "channel_bindings": "channel_id, account_id, chat_id, (COALESCE(thread_id, ''))",
}


def _statement(sql):
    sql = sql.strip().rstrip(";")
    if sql == "BEGIN IMMEDIATE":
        return "BEGIN"
    if sql == "PRAGMA query_only=ON":
        return "SET default_transaction_read_only = on"
    info = re.fullmatch(r"PRAGMA table_info\((\w+)\)", sql)
    if info:
        return (
            "SELECT ordinal_position, column_name AS name FROM information_schema.columns "
            f"WHERE table_schema=current_schema() AND table_name='{info[1]}' ORDER BY ordinal_position"
        )
    if sql.startswith("CREATE") or sql.startswith("--") or sql.startswith("ALTER TABLE"):
        sql = re.sub(r"\bINTEGER\b", "BIGINT", sql)
        sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql)
        sql = re.sub(r"\bBLOB\b", "TEXT", sql)
        sql = sql.replace("key TEXT PRIMARY KEY", 'key TEXT COLLATE "C" PRIMARY KEY')
        return sql
    replace = re.match(r"INSERT OR REPLACE INTO\s+(\w+)\s*\(([\w,\s]+)\)", sql)
    if replace:
        keys = _KEYS[replace[1]]
        cols = [c.strip() for c in replace[2].split(",")]
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in keys.split(", ") and c != "created_at")
        sql = sql.replace("INSERT OR REPLACE", "INSERT", 1) + f" ON CONFLICT ({keys}) DO UPDATE SET {updates}"
    if sql.startswith("INSERT OR IGNORE"):
        sql = sql.replace("INSERT OR IGNORE", "INSERT", 1) + " ON CONFLICT DO NOTHING"
    if "FROM workflow_executions" in sql:
        sql = sql.replace("rowid DESC", "insertion_order DESC")
    sql = sql.replace("? IS NULL", "CAST(? AS BIGINT) IS NULL")
    sql = sql.replace("GLOB 'daily/????-??-??.md'", "LIKE 'daily/____-__-__.md'")
    sql = sql.replace("json_extract(trigger, '$.runImmediately')", "(trigger::jsonb->>'runImmediately')::boolean::int")
    for field in ("retryCount", "maxRetries", "retryAfter"):
        cast = "" if field == "retryAfter" else "::bigint"
        sql = sql.replace(f"json_extract(retry, '$.{field}')", f"(retry::jsonb->>'{field}'){cast}")
    sql = re.sub(r"task_timestamp_us\(([\w.]+)\)", r"(extract(epoch FROM \1::timestamptz)*1000000)::bigint", sql)
    sql = sql.replace(
        "flocks_usage_utc(created_at)", "to_char(created_at::timestamptz AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS.US')"
    )
    return sql


class Row(tuple):
    def keys(self):
        return self.names

    def __getitem__(self, key):
        return super().__getitem__(self.names[key] if isinstance(key, str) else key)


def _rows(cursor):
    names = {c.name: i for i, c in enumerate(cursor.description or ())}

    def build(values):
        row = Row(values)
        row.names = names
        return row

    return build


class ReportReader:
    """Synchronous queries from the SOC dashboard and alert store."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        if sql in {"PRAGMA query_only = ON", "BEGIN"}:
            return self.conn.execute("SELECT 1")
        if sql == "BEGIN IMMEDIATE":
            # Serialize first-seen deduplication and read/merge/write updates.
            return self.conn.execute("SELECT pg_advisory_xact_lock(7382903)")
        if sql.startswith("PRAGMA table_info"):
            sql = sql.replace('"', "")
        sql = _statement(sql)
        sql = re.sub(r"""json_extract\((["\w.]+), '\$\.(\w+)'\)""", r"(\1::jsonb->>'\2')", sql)
        sql = sql.replace(" LIKE ", " ILIKE ")
        sql = sql.replace(
            "sqlite_master WHERE type='table' AND name=",
            "information_schema.tables WHERE table_schema=current_schema() AND table_name=",
        )
        sql = sql.replace("date(created_at, 'localtime')", "created_at::timestamptz::date")
        sql = re.sub(r"julianday\((COALESCE\([\w, ]+\)|\?)\)", r"(\1)::timestamptz", sql)
        if params:
            sql = sql.replace("%", "%%").replace("?", "%s")
        return self.conn.execute(sql, params or None)

    def executemany(self, sql, rows):
        with self.conn.cursor() as cursor:
            cursor.executemany(sql.replace("?", "%s"), rows)

    def commit(self):
        self.conn.commit()


@contextmanager
def report_reader(timeout, *, writable=False):
    import psycopg

    options = f"-c statement_timeout={int(timeout * 1000)}"
    if not writable:
        options += " -c default_transaction_read_only=on"
    with psycopg.connect(connection_string(), row_factory=_rows, connect_timeout=3, options=options) as conn:
        yield ReportReader(conn)


class Cursor:
    def __init__(self, operation):
        self.operation = operation

    async def __aenter__(self):
        self.cursor = await self.operation
        return self

    def __await__(self):
        return self.__aenter__().__await__()

    async def __aexit__(self, *args):
        await self.close()

    @property
    def rowcount(self):
        return self.cursor.rowcount

    async def close(self):
        self.cursor.close()

    async def fetchone(self):
        return self.cursor.fetchone()

    async def fetchall(self):
        return self.cursor.fetchall()

    def __aiter__(self):
        return self

    async def __anext__(self):
        row = await self.fetchone()
        if row is None:
            raise StopAsyncIteration
        return row


class Connection:
    def __init__(self, conn):
        self.conn = conn

    @property
    def in_transaction(self):
        return self.conn.info.transaction_status != 0

    def _run(self, sql, args, many):
        import psycopg

        sql = _statement(sql)
        cur = self.conn.cursor()
        if sql == "BEGIN" and not self.conn.autocommit:
            # Psycopg opens a transaction itself before the first command.
            sql = "SELECT 1"
        if args or many:
            sql = sql.replace("%", "%%").replace("?", "%s")
        try:
            if many:
                cur.executemany(sql, args)
            else:
                cur.execute(sql, args or None)
        except psycopg.errors.UniqueViolation:
            raise sqlite3.IntegrityError("UNIQUE constraint failed") from None
        return cur

    def execute(self, sql, parameters=()):
        return Cursor(asyncio.to_thread(self._run, sql, parameters, False))

    async def executescript(self, sql):
        await self.execute(sql)

    async def executemany(self, sql, parameters):
        return await Cursor(asyncio.to_thread(self._run, sql, parameters, True))

    async def commit(self):
        await asyncio.to_thread(self.conn.commit)

    async def rollback(self):
        await asyncio.to_thread(self.conn.rollback)

    async def close(self):
        await asyncio.to_thread(self.conn.close)


async def connect(*, autocommit=False):
    try:
        import psycopg
    except ImportError:
        raise db_backend.BackendConfigurationError("Install PostgreSQL support with uv sync --locked") from None

    dsn = connection_string()
    try:
        conn = await asyncio.to_thread(
            psycopg.connect,
            dsn,
            connect_timeout=10,
            autocommit=autocommit,
            row_factory=_rows,
            options="-c timezone=UTC",
            application_name="flocks",
        )
    except psycopg.Error:
        raise db_backend.BackendConfigurationError(
            "PostgreSQL connection failed. Check DSN, credentials and network."
        ) from None
    return Connection(conn)

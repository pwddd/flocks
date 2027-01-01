"""Offline, one-way import of Flocks SQLite databases into an empty PostgreSQL schema."""

import argparse
import asyncio
from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3

import psycopg
from psycopg import sql

from flocks.auth.service import AuthService
from flocks.channel.inbound import session_binding
from flocks.scene_data.postgres_store import SCHEMA as SCENE_SCHEMA, _numeric_json
from flocks.storage import postgres, Storage
from flocks.task.store import TaskStore
from flocks.tool.device import models  # noqa: F401 - register device schema
from flocks.workflow.store import WorkflowStore

# Fixed order so that referenced parents precede children. Derived dashboard
# facts and full-text shadow tables are rebuilt by PostgreSQL.
TABLES = (
    "storage",
    "users",
    "user_sessions",
    "usage_records",
    "channel_bindings",
    "device_groups",
    "device_integrations",
    "device_tool_settings",
    "memory_files",
    "memory_chunks",
    "memory_embedding_cache",
    "memory_fts",
    "session_transcript_index_state",
    "session_transcript_fts",
    "session_transcript_meta",
    "task_schedulers",
    "task_executions",
    "task_execution_queue_refs",
    "workflow_executions",
    "workflow_execution_steps",
    "workflow_stats",
    "workflow_configs",
    "workflow_kv",
    "scene_records",
    "alert_records",
    "alert_records_superseded",
    "soc_dashboard_activity",
    "soc_dashboard_workflow_stats_samples",
)
FILES = ("flocks.db", "tasks.db", "workflow.db", "soc.db", "scene_data.db")
SERIAL = {"session_transcript_index_state": "id", "alert_records": "rowid", "soc_dashboard_activity": "activity_id"}


async def initialize():
    await Storage.init()
    await AuthService.init()
    await TaskStore.init()
    await WorkflowStore.init()
    await session_binding.close_binding_db()
    await WorkflowStore.close()
    await TaskStore.close()
    await Storage.shutdown()


def read_sources(directory, stack):
    sources = {}
    for name in FILES:
        file = directory / name
        if not file.is_file():
            continue
        db = stack.enter_context(closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError(f"Integrity check failed: {name}")
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            if table.startswith(("sqlite_", "memory_fts_", "session_transcript_fts_")) or table in (
                "soc_dashboard_alert_facts",
                "soc_dashboard_meta",
            ):
                continue
            if table not in TABLES:
                raise ValueError(f"Unsupported table in {name}: {table}")
            if not db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                continue
            if table in sources:
                raise ValueError(f"Multiple nonempty sources for {table}")
            sources[table] = db
    if not sources:
        raise ValueError("No Flocks data found in source directory")
    return sources


def copy_table(conn, db, table):
    import json

    projection = "rowid, *" if table in ("session_transcript_fts", "alert_records") else "*"
    order = "" if table == "scene_records" else " ORDER BY rowid"
    rows = db.execute(f'SELECT {projection} FROM "{table}"{order}')
    columns = [d[0] for d in rows.description]
    target = sql.Identifier(table)
    statement = sql.SQL("COPY {} ({}) FROM STDIN").format(target, sql.SQL(", ").join(map(sql.Identifier, columns)))
    count = 0
    with conn.cursor() as cursor, cursor.copy(statement) as writer:
        for row in rows:
            if table == "scene_records":
                values = list(row)
                i = columns.index("data")
                values[i] = _numeric_json(json.loads(values[i]))
                row = values
            writer.write_row(row)
            count += 1
    actual = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(target)).fetchone()[0]
    if actual != count:
        raise ValueError(f"Row count mismatch for {table}: {count} vs {actual}")
    if table in SERIAL:
        column = SERIAL[table]
        conn.execute(
            sql.SQL("SELECT setval(pg_get_serial_sequence(%s, %s), max({})) FROM {}").format(
                sql.Identifier(column), target
            ),
            (table, column),
        )
    print(f"{table}: {count}")


def migrate(directory):
    if not postgres.enabled():
        raise ValueError("Select PostgreSQL as the destination")
    with ExitStack() as stack:
        sources = read_sources(directory, stack)
        conn = stack.enter_context(psycopg.connect(postgres.connection_string(), connect_timeout=10))
        conn.execute("SELECT pg_advisory_lock(7382904)")
        # Reject populated destinations before running any startup maintenance.
        for table in TABLES:
            if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]:
                if conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))).fetchone():
                    raise ValueError(f"Destination is not empty: {table}")
        conn.commit()  # release read locks before bootstrap DDL on separate connections
        asyncio.run(initialize())
        conn.execute(SCENE_SCHEMA)
        conn.execute(
            sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.SQL(", ").join(map(sql.Identifier, TABLES)))
        )
        for table in TABLES:
            if conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))).fetchone():
                raise ValueError(f"Destination changed during setup: {table}")
        for table in TABLES:
            if table not in sources:
                continue
            if table == "soc_dashboard_activity":
                # Only the trigger-generated events of this transaction exist.
                conn.execute("DELETE FROM soc_dashboard_activity")
            copy_table(conn, sources[table], table)
    print("Import committed. SQLite sources were opened read-only.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Directory of stopped SQLite databases")
    migrate(parser.parse_args().directory)

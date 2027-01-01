"""Run only against a disposable integration database, outside SQLite pytest fixtures."""

import asyncio
import sys
import uuid

import psycopg
from psycopg import sql

from flocks.storage.postgres import connection_string
from flocks.auth.service import AuthService
from flocks.channel.base import ChatType
from flocks.channel.inbound.session_binding import SessionBinding, SessionBindingService, close_binding_db
from flocks.provider.usage_service import RecordUsageRequest, record_usage, get_usage_stats
from flocks.storage.vector import replace_memory_file_index, fts_search
from flocks.scene_data.backend import default_store
from flocks.scene_data.client import LocalTransport, SceneData, SceneDataClient
from flocks.scene_data.conformance import CASES
from flocks.storage.session_search import session_fts_search, upsert_session_document
from flocks.storage.storage import Storage
from flocks.task.models import TaskScheduler
from flocks.task.store import TaskStore
from flocks.tool.device import models  # noqa: F401 - register DDL
from flocks.workflow.store import WorkflowStore
from flocks.workflow.soc_store import alerts, dashboard, overview, triage


def reject_sqlite(event, args):
    if event == "sqlite3.connect":
        raise AssertionError(f"Unexpected SQLite access: {args[0]}")


def verify_committed_rows(*tables):
    # A separate connection cannot see uncommitted writes or in-memory caches.
    with psycopg.connect(connection_string()) as conn:
        for table in tables:
            query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            count = conn.execute(query).fetchone()[0]
            assert count > 0, f"No committed rows in {table}"
            print(f"PostgreSQL {table}: {count} rows")


def check_alerts(key):
    event = dict(
        dedup_key=key, threat_name=key, triage_status="completed", asset_date="2026-12-30", dport=443, triage_ms=35
    )
    assert triage.persist_triage_alerts([event], key)["inserted_rows"] == 1
    event["triage_status"] = "updated"
    assert triage.persist_triage_alerts([event], key)["updated_rows"] == 1
    result = alerts.search({"keyword": key, "fields": {"dport": "443"}}, limit=5, offset=0)
    assert result["total"] == 1 and "updated" in result["rows"][0]["record_json"]
    assert overview.find_sources(overview.settings(), "2026-12-30", "2026-12-30")
    sources = dashboard.find_sources("2026-12-30", "2026-12-30")
    assert sources
    assert list(dashboard.iter_records(sources[0], triage_only=True))
    assert dashboard.read_triage(sources)
    assert dashboard.activity({})


async def main():
    assert Storage.uses_postgres()
    key = "smoke-" + uuid.uuid4().hex
    await Storage.init()
    await AuthService.init()
    if not await AuthService.has_users():
        password = uuid.uuid4().hex
        await AuthService.bootstrap_admin("pgtest", password)
        admin, token = await AuthService.login("pgtest", password)
        assert admin.role == "admin"
        await AuthService.revoke_session(token)
    await TaskStore.init()
    await WorkflowStore.init()
    check_alerts(key)
    bindings = SessionBindingService()
    await bindings._insert(SessionBinding("test", "default", key, ChatType.DIRECT, None, key, None, 1, 1))
    assert (await bindings.get_binding("test", key)).session_id == key
    await Storage.set(key, "original")

    async def fail(db):
        raise RuntimeError("rollback")

    try:
        await Storage.mutate_many(set_entries=[(key, "changed", "json")], transaction_hook=fail)
    except RuntimeError as exc:
        assert str(exc) == "rollback"
    else:
        raise AssertionError("transaction hook did not run")
    assert await Storage.get(key) == "original"
    await Storage.set_many([(key, {"text": "中文 % ?"}, "json")])
    assert key in await Storage.list_keys(key)
    await WorkflowStore.kv_put(key, [1, 2])
    assert await WorkflowStore.kv_get(key) == [1, 2]
    for status in ("running", "completed"):
        await WorkflowStore.upsert_execution({"id": key, "workflowId": key, "status": status})
    assert (await WorkflowStore.list_executions(key))[0]["status"] == "completed"
    assert alerts.workflow_runs(key)["executions"][0]["id"] == key
    assert dashboard.task_center_workflows()[1] > 0
    job = TaskScheduler(title=key)
    await TaskStore.create_scheduler(job)
    verify_committed_rows("task_schedulers")
    assert dashboard.task_center_tasks()[1]
    await TaskStore.list_schedulers(scheduled_only=True)
    assert (await TaskStore.get_scheduler(job.id)).title == key
    await TaskStore.list_retryable_failed_executions()
    await TaskStore.finish_queue_ref(key)
    await TaskStore.delete_scheduler(job.id)
    await record_usage(RecordUsageRequest(provider_id="demo", model_id="test", input_tokens=7))
    await get_usage_stats(provider_id="demo")
    assert dashboard.token_usage()["totalTokens"] >= 7
    entry = dict(scope="project", scope_id=key, path="test.md", hash=key, size=5, mtime=1)
    chunk = dict(entry, id=key, source="memory", start_line=1, end_line=1, text="smoke")
    await replace_memory_file_index(Storage.get_db_path(), file_entry=entry, chunks=[chunk])
    assert (await fts_search(Storage.get_db_path(), key, "smoke"))[0]["id"] == key
    async with Storage.connect() as db:
        await db.execute(
            "INSERT INTO device_groups (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (key, key, 1, 1),
        )
        row = await (await db.execute("SELECT current_database(), current_user")).fetchone()
        print("PostgreSQL", tuple(row))
        await upsert_session_document(
            db,
            project_id=key,
            message={"id": key, "sessionID": key, "role": "user"},
            parts=[{"type": "text", "text": "postgres smoke test"}],
        )
        await db.commit()
    hits = await session_fts_search(db_path=Storage.get_db_path(), project_id=key, query="smoke", max_results=1)
    assert len(hits) == 1
    await close_binding_db()
    await WorkflowStore.close()
    await TaskStore.close()
    await Storage.shutdown()
    await Storage.init()
    assert await Storage.get(key) == {"text": "中文 % ?"}
    assert not Storage.get_db_path().exists()
    await Storage.shutdown()
    verify_committed_rows(
        "users",
        "storage",
        "channel_bindings",
        "device_groups",
        "usage_records",
        "memory_chunks",
        "session_transcript_fts",
        "workflow_executions",
        "workflow_kv",
        "alert_records",
        "soc_dashboard_alert_facts",
    )


if __name__ == "__main__":
    sys.addaudithook(reject_sqlite)
    asyncio.run(main())
    service = SceneDataClient(LocalTransport(default_store()))
    for case in CASES:
        print(case.__name__)
        case(SceneData("t-" + uuid.uuid4().hex, client=service))
    verify_committed_rows("scene_records")
    print(f"PostgreSQL integration passed, including {len(CASES)} scene cases")

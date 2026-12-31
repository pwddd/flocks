"""Round trip the five legacy stores through the offline importer in Compose."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile


async def seed():
    from flocks.scene_data.backend import default_store
    from flocks.scene_data.client import LocalTransport, SceneData, SceneDataClient
    from flocks.storage.storage import Storage
    from flocks.task.models import TaskScheduler
    from flocks.task.store import TaskStore
    from flocks.workflow.soc_store import triage
    from flocks.workflow.store import WorkflowStore

    assert not Storage.uses_postgres()
    await Storage.init()
    await TaskStore.init()
    await WorkflowStore.init()
    await Storage.set("legacy", {"text": "迁移"})
    await TaskStore.create_scheduler(TaskScheduler(title="legacy"))
    await WorkflowStore.kv_put("legacy", [1, 2])
    scene = SceneData("legacy", client=SceneDataClient(LocalTransport(default_store())))
    scene.insert("items", {"id": "legacy", "n": 7})
    event = dict(dedup_key="legacy", threat_name="legacy", asset_date="2026-12-30", triage_status="completed")
    assert triage.persist_triage_alerts([event], "legacy")["inserted_rows"] == 1
    await WorkflowStore.close()
    await TaskStore.close()
    await Storage.shutdown()


def verify(root):
    import psycopg

    from flocks.storage import postgres
    from flocks.storage.import_sqlite import FILES, migrate

    env = dict(os.environ, FLOCKS_ROOT=str(root), FLOCKS_CONFIG_DIR=str(root / "config"), FLOCKS_DB_BACKEND="sqlite")
    env.pop("FLOCKS_DB_DSN_FILE", None)
    env.pop("FLOCKS_DB_DSN", None)
    subprocess.run([sys.executable, __file__, "seed"], env=env, check=True)
    source = root / "data"
    assert all((source / name).is_file() for name in FILES)
    dsn = postgres.connection_string().rsplit("/", 1)[0] + "/flocks_import_test"
    os.environ.pop("FLOCKS_DB_DSN_FILE", None)
    os.environ["FLOCKS_DB_DSN"] = dsn
    migrate(source)
    with psycopg.connect(dsn) as conn:
        for query, expected in (
            ("SELECT value::jsonb->>'text' FROM storage WHERE key='legacy'", "迁移"),
            ("SELECT title FROM task_schedulers WHERE title='legacy'", "legacy"),
            ("SELECT value::jsonb FROM workflow_kv WHERE key='legacy'", [1, 2]),
            ("SELECT data::jsonb->>'n' FROM scene_records WHERE id='legacy'", "7"),
            ("SELECT threat_name FROM alert_records WHERE threat_name='legacy'", "legacy"),
            ("SELECT count(*) FROM soc_dashboard_alert_facts", 1),
        ):
            assert conn.execute(query).fetchall() == [(expected,)], query
    try:
        migrate(source)
    except ValueError as error:
        assert "Destination is not empty" in str(error)
    else:
        raise AssertionError("Importer accepted a populated destination")
    print("Five-file SQLite migration passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["seed"]:
        asyncio.run(seed())
    else:
        with tempfile.TemporaryDirectory() as temp:
            verify(Path(temp))

"""PostgreSQL schema for SOC alerts, their dashboard projection and activity log."""


def schema():
    from .dashboard import _FACT_COLUMNS, _fact_expressions

    # Reuse the same projection rules as the SQLite dashboard. Extract JSON
    # fields once per committed alert change, not on every dashboard poll.
    columns = ", ".join(_FACT_COLUMNS)
    expressions = ", ".join(_fact_expressions("NEW"))
    return f"""
    CREATE TABLE IF NOT EXISTS alert_records (
        rowid BIGSERIAL UNIQUE NOT NULL,
        row_id TEXT PRIMARY KEY,
        record_id TEXT,
        asset_date TEXT NOT NULL,
        source_file TEXT NOT NULL,
        line_number BIGINT NOT NULL,
        event_time BIGINT,
        source_type TEXT,
        threat_name TEXT,
        dedup_key TEXT,
        is_duplicate BIGINT NOT NULL DEFAULT 0,
        record_json TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_records_first_seen_dedup_key
        ON alert_records(dedup_key) WHERE dedup_key IS NOT NULL AND dedup_key <> '';
    CREATE INDEX IF NOT EXISTS idx_alert_records_asset_event ON alert_records(asset_date, event_time);
    CREATE INDEX IF NOT EXISTS idx_alert_records_event ON alert_records(event_time DESC, rowid DESC);
    CREATE TABLE IF NOT EXISTS alert_records_superseded AS
        SELECT row_id, record_id, asset_date, source_file, line_number, event_time, source_type,
               threat_name, dedup_key, is_duplicate, record_json, rowid AS source_rowid,
               NULL::text AS superseded_batch, NULL::text AS superseded_at
        FROM alert_records WITH NO DATA;
    CREATE TABLE IF NOT EXISTS soc_dashboard_alert_facts (
        alert_row_id BIGINT PRIMARY KEY REFERENCES alert_records(rowid) ON DELETE CASCADE,
        row_key TEXT NOT NULL, asset_date TEXT NOT NULL, event_time BIGINT,
        source_type TEXT, threat_name TEXT, threat_type TEXT, is_duplicate BIGINT,
        phase TEXT, direction TEXT, result TEXT, protocol TEXT, severity TEXT,
        response_code TEXT, port TEXT, has_triage BIGINT, triage_persisted_at TEXT,
        triage_status TEXT, triage_source TEXT, triage_attack_verdict TEXT, risk_level TEXT,
        triage_ms BIGINT, triage_attack_success TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_soc_facts_asset_event ON soc_dashboard_alert_facts(asset_date, event_time);
    CREATE TABLE IF NOT EXISTS soc_dashboard_workflow_stats_samples (
        workflow_id TEXT NOT NULL, sampled_at BIGINT NOT NULL, call_count BIGINT NOT NULL,
        success_count BIGINT NOT NULL DEFAULT 0, error_count BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (workflow_id, sampled_at)
    );
    CREATE TABLE IF NOT EXISTS soc_dashboard_activity (
        activity_id BIGSERIAL PRIMARY KEY, event_key TEXT UNIQUE, alert_row_id BIGINT NOT NULL,
        record_row_id TEXT NOT NULL, asset_date TEXT NOT NULL, event_time BIGINT, record_json TEXT NOT NULL
    );
    ALTER TABLE soc_dashboard_activity ADD COLUMN IF NOT EXISTS event_key TEXT;
    CREATE INDEX IF NOT EXISTS idx_soc_activity_event ON soc_dashboard_activity(event_time DESC, activity_id DESC);
    CREATE OR REPLACE FUNCTION flocks_project_alert() RETURNS trigger LANGUAGE plpgsql AS $body$
    DECLARE
        doc jsonb := NEW.record_json::jsonb;
        prior jsonb;
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            prior := OLD.record_json::jsonb;
            DELETE FROM soc_dashboard_alert_facts WHERE alert_row_id = NEW.rowid;
        END IF;
        INSERT INTO soc_dashboard_alert_facts ({columns}) VALUES ({expressions});
        IF (NULLIF(doc->>'triage_status', '') IS NOT NULL OR NULLIF(doc->>'_triage_persisted_at', '') IS NOT NULL
            OR doc->>'triage_report' IS NOT NULL) AND
           (prior IS NULL OR prior->>'triage_status' IS DISTINCT FROM doc->>'triage_status'
             OR prior->>'_triage_persisted_at' IS DISTINCT FROM doc->>'_triage_persisted_at'
             OR prior->>'triage_report' IS DISTINCT FROM doc->>'triage_report') THEN
            INSERT INTO soc_dashboard_activity(alert_row_id, record_row_id, asset_date, event_time, record_json)
            VALUES (NEW.rowid, NEW.row_id, NEW.asset_date, NEW.event_time, NEW.record_json);
        END IF;
        RETURN NEW;
    END
    $body$;
    CREATE OR REPLACE TRIGGER flocks_alert_changed AFTER INSERT OR UPDATE ON alert_records
        FOR EACH ROW EXECUTE FUNCTION flocks_project_alert();
    """

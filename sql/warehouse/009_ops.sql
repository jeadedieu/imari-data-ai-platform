-- Phase 9: operational alerts raised by the orchestrated pipeline (Airflow) and its checks.
-- Kept in the warehouse, next to the data they are about, so they outlive Airflow's own logs and can be
-- queried, reported and acknowledged like any other governed record.
CREATE TABLE IF NOT EXISTS meta.pipeline_alert (
    alert_id        bigserial   PRIMARY KEY,
    raised_at       timestamptz NOT NULL DEFAULT now(),
    severity        text        NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    source          text        NOT NULL,                 -- e.g. imari_monthly_returns.quality_gate
    period_start    date,                                 -- the reporting month it concerns, if any
    message         text        NOT NULL,
    details         jsonb       NOT NULL DEFAULT '{}',
    acknowledged_at timestamptz,
    acknowledged_by text
);
CREATE INDEX IF NOT EXISTS ix_pipeline_alert_open ON meta.pipeline_alert (raised_at DESC)
    WHERE acknowledged_at IS NULL;
COMMENT ON TABLE meta.pipeline_alert IS
    'Operational alerts from the orchestrated pipeline: failed tasks, returns that failed quality or are missing, stale data.';

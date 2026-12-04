-- =============================================================================
-- DATA QUALITY results: the registry, every run, every rule result, every failing record.
-- Keeping history makes quality measurable over time ("are we getting better?").
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS meta;

CREATE TABLE IF NOT EXISTS meta.dq_rule (
    rule_id         text PRIMARY KEY,
    name            text NOT NULL,
    requirement     text NOT NULL,
    dimension       text NOT NULL CHECK (dimension IN
                    ('Completeness', 'Validity', 'Accuracy', 'Consistency', 'Timeliness', 'Uniqueness')),
    severity        text NOT NULL CHECK (severity IN ('critical', 'warning')),
    owner           text NOT NULL,
    steward         text NOT NULL,
    table_name      text NOT NULL,
    scope           text,
    failed_when     text NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meta.dq_run (
    run_id          bigserial PRIMARY KEY,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    rules_run       integer,
    rules_errored   integer
);

-- Exactly which return versions a run checked. Certification needs this EVIDENCE: a return
-- that no run has checked is "unchecked", never "certified" (fail closed, not open).
CREATE TABLE IF NOT EXISTS meta.dq_run_scope (
    run_id          bigint NOT NULL REFERENCES meta.dq_run (run_id) ON DELETE CASCADE,
    submission_id   bigint NOT NULL,
    PRIMARY KEY (run_id, submission_id)
);

CREATE TABLE IF NOT EXISTS meta.dq_result (
    run_id          bigint NOT NULL REFERENCES meta.dq_run (run_id) ON DELETE CASCADE,
    rule_id         text NOT NULL REFERENCES meta.dq_rule (rule_id),
    rows_checked    integer,
    rows_failed     integer,
    pass_rate       numeric(7, 4),
    error           text,                         -- the RULE itself failed to run (not the data)
    PRIMARY KEY (run_id, rule_id)
);

CREATE TABLE IF NOT EXISTS meta.dq_failure (
    run_id          bigint NOT NULL REFERENCES meta.dq_run (run_id) ON DELETE CASCADE,
    rule_id         text NOT NULL REFERENCES meta.dq_rule (rule_id),
    record_key      jsonb NOT NULL,
    details         jsonb
);
CREATE INDEX IF NOT EXISTS ix_dq_failure_run ON meta.dq_failure (run_id, rule_id);

CREATE TABLE IF NOT EXISTS meta.profile_column (
    profiled_at     timestamptz NOT NULL,
    table_name      text NOT NULL,
    column_name     text NOT NULL,
    data_type       text NOT NULL,
    row_count       bigint NOT NULL,
    null_count      bigint NOT NULL,
    null_pct        numeric(6, 2) NOT NULL,
    distinct_count  bigint NOT NULL,
    min_value       text,
    max_value       text,
    mean            double precision,
    stddev          double precision,
    PRIMARY KEY (profiled_at, table_name, column_name)
);

-- Views over the LATEST run: what the scorecard and the AI assistant will read -------------
CREATE OR REPLACE VIEW meta.dq_latest_result AS
SELECT r.*, q.name, q.requirement, q.dimension, q.severity, q.owner, q.steward, q.table_name, run.finished_at
FROM meta.dq_result r
JOIN meta.dq_rule q USING (rule_id)
JOIN meta.dq_run run USING (run_id)
WHERE r.run_id = (SELECT max(run_id) FROM meta.dq_run WHERE finished_at IS NOT NULL);

CREATE OR REPLACE VIEW meta.dq_scorecard_dimension AS
SELECT dimension,
       count(*)                                                       AS rules,
       sum(rows_checked)                                              AS rows_checked,
       sum(rows_failed)                                               AS rows_failed,
       round(100 * (1 - sum(rows_failed)::numeric / nullif(sum(rows_checked), 0)), 2) AS score_pct
FROM meta.dq_latest_result
WHERE error IS NULL
GROUP BY dimension;

CREATE OR REPLACE VIEW meta.dq_scorecard_institution AS
SELECT f.record_key ->> 'institution_code'                            AS institution_code,
       count(*) FILTER (WHERE q.severity = 'critical')                AS critical_failures,
       count(*) FILTER (WHERE q.severity = 'warning')                 AS warnings,
       string_agg(DISTINCT f.rule_id, ', ' ORDER BY f.rule_id)        AS rules_failed
FROM meta.dq_failure f
JOIN meta.dq_rule q USING (rule_id)
WHERE f.run_id = (SELECT max(run_id) FROM meta.dq_run WHERE finished_at IS NOT NULL)
  AND f.record_key ? 'institution_code'
GROUP BY 1;

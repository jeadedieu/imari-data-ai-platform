-- =============================================================================
-- WAREHOUSE raw layer: data as delivered by each source, plus lineage columns.
-- Sources that are already typed (the returns database) keep their types;
-- the World Bank API values are kept as delivered (numbers, or null when missing).
-- Safe to re-run.
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS meta;

-- World Bank: indicator definitions (they feed the business glossary in Phase 4) ---------
CREATE TABLE IF NOT EXISTS raw.wb_indicator (
    indicator_id        text PRIMARY KEY,
    name                text NOT NULL,
    unit                text,
    source_note         text,
    source_organization text,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

-- World Bank: one value per indicator, country and year -----------------------------
CREATE TABLE IF NOT EXISTS raw.wb_observation (
    indicator_id        text NOT NULL,
    country_iso3        text NOT NULL,
    country_name        text NOT NULL,
    year                integer NOT NULL,
    value               double precision,          -- null = not published (yet)
    obs_status          text,
    source_last_updated date,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (indicator_id, country_iso3, year)
);

-- Returns system: copies of the OLTP tables ---------------------------------------
-- Reference tables (small): fully refreshed on every load.
CREATE TABLE IF NOT EXISTS raw.returns_institution (
    institution_id      integer PRIMARY KEY,
    code                text NOT NULL,
    name                text NOT NULL,
    institution_type    text NOT NULL,
    licensed_on         date NOT NULL,
    is_active           boolean NOT NULL,
    updated_at          timestamptz NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS raw.returns_report_item (
    item_code           text PRIMARY KEY,
    name                text NOT NULL,
    description         text NOT NULL,
    category            text NOT NULL,
    unit                text NOT NULL,
    can_be_negative     boolean NOT NULL,
    is_required         boolean NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS raw.returns_reporting_period (
    period_start        date PRIMARY KEY,
    period_end          date NOT NULL,
    due_date            date NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

-- Transactional tables: loaded incrementally (watermark on updated_at / occurred_at).
CREATE TABLE IF NOT EXISTS raw.returns_submission (
    submission_id       bigint PRIMARY KEY,
    institution_id      integer NOT NULL,
    period_start        date NOT NULL,
    version             integer NOT NULL,
    status              text NOT NULL,
    submitted_at        timestamptz NOT NULL,
    submitted_by        text NOT NULL,
    updated_at          timestamptz NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS raw.returns_submission_line (
    submission_id       bigint NOT NULL,
    item_code           text NOT NULL,
    value               numeric(18, 2) NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (submission_id, item_code)
);

CREATE TABLE IF NOT EXISTS raw.returns_submission_event (
    event_id            bigint PRIMARY KEY,
    institution_id      integer NOT NULL,
    period_start        date NOT NULL,
    event_type          text NOT NULL,
    submission_id       bigint,
    detail              text,
    occurred_at         timestamptz NOT NULL,
    _source             text NOT NULL,
    _loaded_at          timestamptz NOT NULL DEFAULT now()
);

-- The pipeline's diary ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta.load_log (
    id                  bigserial PRIMARY KEY,
    source              text NOT NULL,
    strategy            text NOT NULL,
    rows_received       integer NOT NULL,
    rows_inserted       integer,
    rows_updated        integer,
    detail              text,
    loaded_at           timestamptz NOT NULL DEFAULT now()
);

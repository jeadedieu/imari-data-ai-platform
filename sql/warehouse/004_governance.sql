-- =============================================================================
-- Governance metadata: the data catalogue, business glossary, lineage and policy results.
-- Rebuilt by `python -m imari.governance build` from metadata harvested out of dbt, the
-- PostgreSQL information_schema and ClickHouse's system tables (never typed in by hand).
-- =============================================================================

-- Who is accountable (from config/governance/domains.yml)
CREATE TABLE IF NOT EXISTS meta.data_domain (
    domain          text PRIMARY KEY,
    description     text NOT NULL,
    owner           text NOT NULL,      -- accountable
    steward         text NOT NULL       -- responsible day to day
);

-- Every governed data asset (table, view, source-system table)
CREATE TABLE IF NOT EXISTS meta.catalog_asset (
    asset_id        text PRIMARY KEY,   -- e.g. mart.fct_prudential_monthly, clickhouse.fact_payment
    platform        text NOT NULL,      -- external | warehouse | analytics
    layer           text NOT NULL,      -- source | raw | staging | intermediate | mart | reference | meta | analytics
    name            text NOT NULL,
    description     text,
    domain          text,               -- NULL = nobody accountable (fails GOV-01)
    classification  text,               -- default for the asset's columns
    row_count       bigint,
    harvested_at    timestamptz NOT NULL DEFAULT now()
);
-- Added in Phase 5: the columns that identify one row (marts declare it in dbt meta).
ALTER TABLE meta.catalog_asset ADD COLUMN IF NOT EXISTS grain text[];

CREATE TABLE IF NOT EXISTS meta.catalog_column (
    asset_id                text NOT NULL REFERENCES meta.catalog_asset (asset_id) ON DELETE CASCADE,
    column_name             text NOT NULL,
    position                integer,
    data_type               text,
    description             text,
    classification          text,       -- effective: the column's own, else the asset's
    classification_source   text,       -- column | asset
    in_database             boolean NOT NULL,  -- false = documented but missing (fails GOV-04)
    PRIMARY KEY (asset_id, column_name)
);

-- Table-level lineage: data flows from source to target
CREATE TABLE IF NOT EXISTS meta.lineage_edge (
    source          text NOT NULL,
    target          text NOT NULL,
    via             text NOT NULL,      -- extract | dbt | publish | materialized_view:<name>
    PRIMARY KEY (source, target)
);
CREATE INDEX IF NOT EXISTS ix_lineage_target ON meta.lineage_edge (target);

-- Business glossary (from config/governance/glossary.yml)
CREATE TABLE IF NOT EXISTS meta.glossary_term (
    term_id         text PRIMARY KEY,
    name            text NOT NULL,
    domain          text NOT NULL,
    status          text NOT NULL CHECK (status IN ('approved', 'draft')),
    definition      text NOT NULL,
    formula         text,
    unit            text,
    synonyms        text[],
    dq_rules        text[]
);

-- Which columns implement which business term (glossary <-> catalogue)
CREATE TABLE IF NOT EXISTS meta.glossary_term_column (
    term_id         text NOT NULL REFERENCES meta.glossary_term (term_id) ON DELETE CASCADE,
    asset_id        text NOT NULL,
    column_name     text NOT NULL,
    PRIMARY KEY (term_id, asset_id, column_name)
);

-- Result of every policy check, every run (history kept for governance metrics)
CREATE TABLE IF NOT EXISTS meta.governance_result (
    id              bigserial PRIMARY KEY,
    checked_at      timestamptz NOT NULL DEFAULT now(),
    check_id        text NOT NULL,
    check_name      text NOT NULL,
    status          text NOT NULL CHECK (status IN ('passed', 'failed', 'skipped')),
    findings        jsonb NOT NULL DEFAULT '[]'
);

-- =============================================================================
-- Governance metadata for the analytics layer, stored IN ClickHouse as comments so the
-- data catalogue harvests it from system.tables / system.columns (it travels with the schema).
--
-- Convention:
--   table comment  : '<classification> | <domain> | <description>'
--   column comment : '<classification> | <description>'  (overrides the table's classification)
--                    or just '<description>'               (inherits it)
--
-- Every statement is idempotent, so this file runs on every publish.
-- =============================================================================

-- Migration: payer_id now holds a 60-bit pseudonym (keyed hash), not the raw id.
-- On an existing table the publisher detects the old type and republishes every month.
ALTER TABLE {db}.fact_payment MODIFY COLUMN payer_id UInt64
;
ALTER TABLE {db}.fact_payment MODIFY COMMENT
    'internal | payments_oversight | One row per payment routed through the national switch (transaction fact).'
;
ALTER TABLE {db}.fact_payment COMMENT COLUMN payer_id
    'confidential | Pseudonymised payer: HMAC-SHA256 of the switch payer id with a secret key, truncated to 60 bits. Still personal data; not reversible without the key.'
;
ALTER TABLE {db}.fact_payment COMMENT COLUMN amount_rwf 'Payment amount in Rwandan francs.'
;
ALTER TABLE {db}.agg_payment_daily MODIFY COMMENT
    'internal | payments_oversight | Daily payment count and value per channel and status, maintained by mv_payment_daily.'
;
ALTER TABLE {db}.dim_institution MODIFY COMMENT
    'public | prudential_supervision | Supervised institutions (copy of mart.dim_institution).'
;
ALTER TABLE {db}.dim_district MODIFY COMMENT
    'public | payments_oversight | Rwanda districts and provinces (copy of reference.rw_district).'
;
ALTER TABLE {db}.dim_date MODIFY COMMENT
    'public | data_management | Calendar dimension, 2020-2030.'
;
ALTER TABLE {db}.fact_prudential_monthly MODIFY COMMENT
    'confidential | prudential_supervision | Monthly prudential indicators per institution, certified returns only (copy of mart.fct_prudential_monthly).'
;
ALTER TABLE {db}.fact_prudential_monthly COMMENT COLUMN quality_status
    'internal | certified or needs_review.'
;
ALTER TABLE {db}.fact_macro_indicator MODIFY COMMENT
    'public | macro_statistics | Annual World Bank indicators (copy of mart.fct_macro_indicator).'
;
ALTER TABLE {db}.publish_log MODIFY COMMENT
    'internal | data_management | Reconciliation result of every published month.'

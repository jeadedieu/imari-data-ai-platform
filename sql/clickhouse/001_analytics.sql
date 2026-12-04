-- =============================================================================
-- ClickHouse ANALYTICS layer: a star schema built for fast analytical queries.
--
-- Why it is fast:
--   * column storage: a query reads only the columns it uses, compressed
--   * ORDER BY = the sorting key: data for one day/channel sits together, so filters skip
--     whole blocks ("granules") without scanning them
--   * PARTITION BY month: a month can be replaced or dropped as one unit
--   * LowCardinality(String): repeated text (channel, district) stored as a small dictionary
--
-- Statements are separated by ';' on their own line (the loader splits on that).
-- {db} is replaced with the configured database (CLICKHOUSE_DB): analytics, or analytics_test
-- in tests. Hard-coding the name once sent the test tables into the real database.
-- =============================================================================

-- Dimensions -----------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS {db}.dim_institution
(
    institution_code   String,
    institution_name   String,
    institution_type   LowCardinality(String),
    licensed_on        Date,
    is_active          Bool
)
ENGINE = MergeTree
ORDER BY institution_code
;
CREATE TABLE IF NOT EXISTS {db}.dim_district
(
    district           LowCardinality(String),
    province           LowCardinality(String)
)
ENGINE = MergeTree
ORDER BY district
;
CREATE TABLE IF NOT EXISTS {db}.dim_date
(
    date               Date,
    year               UInt16,
    quarter            UInt8,
    month              UInt8,
    month_start        Date,
    day_of_week        UInt8,
    is_weekend         Bool
)
ENGINE = MergeTree
ORDER BY date
;
-- Facts ----------------------------------------------------------------------------
-- Transaction fact: one row per payment (the large table).
CREATE TABLE IF NOT EXISTS {db}.fact_payment
(
    txn_id             UInt64,
    txn_ts             DateTime64(0, 'Africa/Kigali'),
    txn_date           Date,
    payer_id           UInt64,             -- pseudonym (keyed hash), see 002_metadata.sql
    sender_code        LowCardinality(String),
    receiver_code      LowCardinality(String),
    channel            LowCardinality(String),
    district           LowCardinality(String),
    purpose            LowCardinality(String),
    amount_rwf         Decimal(18, 2),
    status             LowCardinality(String)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(txn_date)
ORDER BY (txn_date, channel, sender_code)
;
-- Pre-aggregated daily summary, kept up to date AUTOMATICALLY by a materialized view.
-- SummingMergeTree adds up rows that share the same key when parts merge.
CREATE TABLE IF NOT EXISTS {db}.agg_payment_daily
(
    txn_date           Date,
    channel            LowCardinality(String),
    status             LowCardinality(String),
    payments           UInt64,
    value_rwf          Decimal(38, 2)
)
ENGINE = SummingMergeTree
PARTITION BY toYYYYMM(txn_date)
ORDER BY (txn_date, channel, status)
;
-- Runs on every INSERT into fact_payment and writes the aggregate of the new rows.
-- (It does NOT react to DROP PARTITION: the loader drops the same partition in both tables.)
CREATE MATERIALIZED VIEW IF NOT EXISTS {db}.mv_payment_daily TO {db}.agg_payment_daily AS
SELECT txn_date, channel, status, count() AS payments, sum(amount_rwf) AS value_rwf
FROM {db}.fact_payment
GROUP BY txn_date, channel, status
;
-- Periodic snapshot fact: one row per institution per month (certified data only).
CREATE TABLE IF NOT EXISTS {db}.fact_prudential_monthly
(
    institution_code          LowCardinality(String),
    period_start              Date,
    total_assets              Decimal(18, 2),
    total_loans               Decimal(18, 2),
    npl                       Decimal(18, 2),
    liquid_assets             Nullable(Decimal(18, 2)),
    total_deposits            Decimal(18, 2),
    total_liabilities         Decimal(18, 2),
    total_equity              Decimal(18, 2),
    tier1_capital             Nullable(Decimal(18, 2)),
    risk_weighted_assets      Nullable(Decimal(18, 2)),
    net_income                Decimal(18, 2),
    npl_ratio                 Nullable(Float64),
    tier1_capital_ratio       Nullable(Float64),
    liquid_assets_ratio       Nullable(Float64),
    loan_to_deposit_ratio     Nullable(Float64),
    return_on_assets_monthly  Nullable(Float64),
    quality_status            LowCardinality(String),
    submission_id             UInt64
)
ENGINE = MergeTree
ORDER BY (institution_code, period_start)
;
CREATE TABLE IF NOT EXISTS {db}.fact_macro_indicator
(
    indicator          LowCardinality(String),
    indicator_id       String,
    country_iso3       LowCardinality(String),
    country_name       String,
    year               UInt16,
    value              Float64
)
ENGINE = MergeTree
ORDER BY (indicator, country_iso3, year)
;
-- Publication log: what was published, when, and whether it reconciled with the source.
CREATE TABLE IF NOT EXISTS {db}.publish_log
(
    published_at       DateTime DEFAULT now(),
    target             String,
    partition_key      String,
    source_rows        UInt64,
    target_rows        UInt64,
    source_amount      Decimal(38, 2),
    target_amount      Decimal(38, 2),
    reconciled         Bool
)
ENGINE = MergeTree
ORDER BY (target, published_at)

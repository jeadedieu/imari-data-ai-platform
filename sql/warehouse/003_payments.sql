-- =============================================================================
-- Payment switch feed: every retail and interbank payment routed through the
-- national switch, landed as delivered. Large (millions of rows): the dataset
-- used to compare PostgreSQL (row store) with ClickHouse (column store).
-- =============================================================================
-- pgcrypto provides hmac(), used to pseudonymise payer ids before they leave the warehouse.
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS raw.payment_transaction (
    txn_id          bigint PRIMARY KEY,
    txn_ts          timestamptz NOT NULL,
    payer_id        integer NOT NULL,
    sender_code     text NOT NULL,          -- institution the payment leaves
    receiver_code   text NOT NULL,          -- institution it arrives at
    channel         text NOT NULL,
    district        text NOT NULL,
    purpose         text NOT NULL,
    amount_rwf      numeric(18, 2) NOT NULL,
    status          text NOT NULL,
    _loaded_at      timestamptz NOT NULL DEFAULT now()
);
-- What an OLTP system would have: fast lookups by id (the primary key) and by time.
CREATE INDEX IF NOT EXISTS ix_payment_txn_ts ON raw.payment_transaction (txn_ts);

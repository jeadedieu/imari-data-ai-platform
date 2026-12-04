"""
Publish the warehouse to ClickHouse, the analytics (OLAP) layer.

  * Small certified tables (dimensions, prudential and macro facts) are rebuilt in a
    side table and swapped in atomically with EXCHANGE TABLES, so readers never see an
    empty or half-loaded table.
  * The large payments fact is published per MONTH PARTITION, driven by reconciliation:
    compare row counts and amounts per month in PostgreSQL and ClickHouse, republish only
    the months that differ (drop partition -> insert), then check again. Every month's
    result goes to the publish_log table. If a month still doesn't match, the run fails.
"""
from __future__ import annotations

import io
import logging

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.olap.ch import run_sql_file

log = logging.getLogger("publish")
DB = config.CLICKHOUSE_DB

# target table -> SELECT on the warehouse producing its columns, in order
SNAPSHOT_TABLES = {
    "dim_institution": "SELECT institution_code, institution_name, institution_type, licensed_on, "
                       "is_active::int FROM mart.dim_institution",
    "dim_district": "SELECT district, province FROM reference.rw_district",
    "fact_prudential_monthly": """
        SELECT institution_code, period_start, total_assets, total_loans, npl, liquid_assets, total_deposits,
               total_liabilities, total_equity, tier1_capital, risk_weighted_assets, net_income, npl_ratio,
               tier1_capital_ratio, liquid_assets_ratio, loan_to_deposit_ratio, return_on_assets_monthly,
               quality_status, submission_id FROM mart.fct_prudential_monthly""",
    "fact_macro_indicator": "SELECT indicator, indicator_id, country_iso3, country_name, year, value "
                            "FROM mart.fct_macro_indicator",
}
PAYMENT_COLUMNS = ["txn_id", "txn_ts", "txn_date", "payer_id", "sender_code", "receiver_code", "channel",
                   "district", "purpose", "amount_rwf", "status"]
PAYMENT_SELECT = """
    SELECT txn_id, to_char(txn_ts AT TIME ZONE 'Africa/Kigali', 'YYYY-MM-DD HH24:MI:SS'),
           (txn_ts AT TIME ZONE 'Africa/Kigali')::date, {payer}, sender_code, receiver_code, channel,
           district, purpose, amount_rwf, status
    FROM raw.payment_transaction
    WHERE txn_ts >= ({m}::date::timestamp AT TIME ZONE 'Africa/Kigali')
      AND txn_ts <  (({m}::date + interval '1 month')::timestamp AT TIME ZONE 'Africa/Kigali')"""

# payer_id is restricted personal data: it never leaves PostgreSQL in clear. ClickHouse receives a
# pseudonym: HMAC-SHA256(payer_id, secret key), first 15 hex digits = a 60-bit integer.
#  * deterministic - the same payer always gets the same pseudonym, so distinct counts still work
#  * keyed         - without the key nobody can rebuild the mapping by hashing all possible ids
#                    (a plain unkeyed hash of a small id space is trivially reversible)
#  * 60 bits       - collisions among 600k payers are practically impossible (~1 in 6 million)
PSEUDONYM_SQL = "('x' || substr(encode(hmac(payer_id::text, {key}, 'sha256'), 'hex'), 1, 15))::bit(60)::bigint"

# Where each ClickHouse table is published from: also read by the data catalogue for lineage.
PUBLISHED_FROM = {**SNAPSHOT_TABLES, "fact_payment": PAYMENT_SELECT}


def _payment_select(month: str) -> str:
    key = "'" + config.PSEUDONYMISATION_KEY.replace("'", "''") + "'"
    return PAYMENT_SELECT.format(m=month, payer=PSEUDONYM_SQL.format(key=key))


def ensure_schema(ch) -> bool:
    """Create or migrate the analytics schema and apply its governance metadata.
    Returns True when a migration changed what the data means, so every month must be republished."""
    ch.command(f"CREATE DATABASE IF NOT EXISTS {DB}")
    old = ch.query_df(f"SELECT type FROM system.columns WHERE database = '{DB}' AND table = 'fact_payment' "
                      f"AND name = 'payer_id'")
    run_sql_file(ch, config.SQL_DIR / "clickhouse" / "001_analytics.sql", DB)
    run_sql_file(ch, config.SQL_DIR / "clickhouse" / "002_metadata.sql", DB)
    needs_republish = not old.empty and old["type"].iloc[0] == "UInt32"
    if needs_republish:
        log.warning("fact_payment held raw payer ids (UInt32): republishing every month with pseudonyms")
    ch.command(f"""INSERT INTO {DB}.dim_date
        SELECT d, toYear(d), toQuarter(d), toMonth(d), toStartOfMonth(d), toDayOfWeek(d), toDayOfWeek(d) >= 6
        FROM (SELECT toDate('2020-01-01') + number AS d FROM numbers(4018))
        WHERE (SELECT count() FROM {DB}.dim_date) = 0""")
    return needs_republish


def _copy_csv(wh: Engine, select: str) -> bytes:
    """PostgreSQL COPY ... TO STDOUT: the fastest way to get rows out, already as CSV."""
    buf = io.BytesIO()
    with wh.connect() as conn:
        raw = conn.connection.driver_connection
        with raw.cursor() as cur, cur.copy(f"COPY ({select}) TO STDOUT (FORMAT csv, NULL '\\N')") as copy:
            for chunk in copy:
                buf.write(chunk)
    return buf.getvalue()


def _columns(ch, table: str) -> list[str]:
    return list(ch.query_df(f"SELECT name FROM system.columns WHERE database = '{DB}' AND table = '{table}' "
                            f"ORDER BY position")["name"])


def publish_snapshots(ch, wh: Engine) -> None:
    for table, select in SNAPSHOT_TABLES.items():
        data = _copy_csv(wh, select)
        side = f"{DB}.{table}__new"
        ch.command(f"DROP TABLE IF EXISTS {side}")
        ch.command(f"CREATE TABLE {side} AS {DB}.{table}")
        ch.insert_csv(side, _columns(ch, table), data)
        ch.command(f"EXCHANGE TABLES {DB}.{table} AND {side}")       # atomic swap
        ch.command(f"DROP TABLE {side}")
        n = int(ch.query_df(f"SELECT count() AS n FROM {DB}.{table}")["n"].iloc[0])
        log.info("published %-26s %6d rows (atomic swap)", table, n)


def _month_totals_pg(wh: Engine) -> pd.DataFrame:
    with wh.connect() as conn:
        return pd.read_sql(text("""
            SELECT to_char(txn_ts AT TIME ZONE 'Africa/Kigali', 'YYYYMM') AS partition_key,
                   count(*) AS rows, sum(amount_rwf) AS amount
            FROM raw.payment_transaction GROUP BY 1"""), conn)


def _month_totals_ch(ch) -> pd.DataFrame:
    return ch.query_df(f"""SELECT toString(toYYYYMM(txn_date)) AS partition_key, count() AS rows,
                           sum(amount_rwf) AS amount FROM {DB}.fact_payment GROUP BY partition_key""")


def _compare(pg: pd.DataFrame, chd: pd.DataFrame) -> pd.DataFrame:
    for df in (pg, chd):
        df["rows"] = df["rows"].astype("int64")
        df["amount"] = df["amount"].astype(float).round(2)
    both = pg.merge(chd, on="partition_key", how="outer", suffixes=("_src", "_tgt"))
    both = both.fillna({"rows_src": 0, "rows_tgt": 0, "amount_src": 0.0, "amount_tgt": 0.0})
    both["reconciled"] = (both["rows_src"] == both["rows_tgt"]) & ((both["amount_src"] - both["amount_tgt"]).abs()
                                                                    < 0.01)
    return both.sort_values("partition_key")


def publish_payments(ch, wh: Engine, full: bool = False) -> int:
    state = _compare(_month_totals_pg(wh), _month_totals_ch(ch))
    todo = state if full else state[~state["reconciled"]]
    log.info("payments: %d of %d months need publishing", len(todo), len(state))
    for key in todo["partition_key"]:
        for table in ("fact_payment", "agg_payment_daily"):          # the MV's target too!
            ch.command(f"ALTER TABLE {DB}.{table} DROP PARTITION {key}")
        month = f"'{key[:4]}-{key[4:]}-01'"
        rows = _copy_csv(wh, _payment_select(month))
        if rows:
            ch.insert_csv(f"{DB}.fact_payment", PAYMENT_COLUMNS, rows)
    after = _compare(_month_totals_pg(wh), _month_totals_ch(ch))
    for r in after[after["partition_key"].isin(todo["partition_key"])].itertuples():
        ch.command(f"""INSERT INTO {DB}.publish_log
            (target, partition_key, source_rows, target_rows, source_amount, target_amount, reconciled)
            VALUES ('fact_payment', '{r.partition_key}', {int(r.rows_src)}, {int(r.rows_tgt)},
                    {r.amount_src:.2f}, {r.amount_tgt:.2f}, {str(bool(r.reconciled)).lower()})""")
    broken = after[~after["reconciled"]]
    if not broken.empty:
        raise RuntimeError(f"ClickHouse does not reconcile with PostgreSQL for months {list(broken.partition_key)}")
    log.info("payments: all %d months reconcile (rows and amounts)", len(after))
    return len(todo)


def publish_all(ch, wh: Engine, full: bool = False) -> None:
    if config.PSEUDONYMISATION_KEY == config.DEV_PSEUDONYMISATION_KEY:
        log.warning("using the development pseudonymisation key: set PSEUDONYMISATION_KEY in .env")
    migrated = ensure_schema(ch)
    publish_snapshots(ch, wh)
    publish_payments(ch, wh, full=full or migrated)

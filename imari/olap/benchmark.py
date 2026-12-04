"""
OLTP vs OLAP benchmark: the same questions asked of PostgreSQL (row store, the raw table)
and ClickHouse (column store, the star schema). Each query runs once to warm up, then
REPEATS times; the median is reported. Results go to docs/benchmarks/olap_vs_oltp.md.

Fairness notes: both databases run locally in Docker with default settings, and
PostgreSQL has the indexes an OLTP system would have (primary key + timestamp index).
"""
from __future__ import annotations

import logging
import platform
import statistics
import time
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config

log = logging.getLogger("benchmark")
DB = config.CLICKHOUSE_DB
REPEATS = 5
LOCAL = "txn_ts AT TIME ZONE 'Africa/Kigali'"

# name: (what it asks, PostgreSQL SQL, ClickHouse SQL)
QUERIES = {
    "monthly_value_by_channel": (
        "Successful payments: count and value per month and channel (full scan + group by)",
        f"SELECT date_trunc('month', {LOCAL}) m, channel, count(*), sum(amount_rwf) FROM raw.payment_transaction "
        "WHERE status = 'success' GROUP BY 1, 2",
        f"SELECT toStartOfMonth(txn_date) m, channel, count(), sum(amount_rwf) FROM {DB}.fact_payment "
        "WHERE status = 'success' GROUP BY m, channel"),
    "top_districts_merchant_2025": (
        "Top 10 districts by merchant payment value in 2025",
        f"SELECT district, sum(amount_rwf) v FROM raw.payment_transaction WHERE purpose = 'merchant' "
        f"AND {LOCAL} >= '2025-01-01' AND {LOCAL} < '2026-01-01' GROUP BY district ORDER BY v DESC LIMIT 10",
        f"SELECT district, sum(amount_rwf) v FROM {DB}.fact_payment WHERE purpose = 'merchant' "
        "AND txn_date >= '2025-01-01' AND txn_date < '2026-01-01' GROUP BY district ORDER BY v DESC LIMIT 10"),
    "distinct_payers_per_month": (
        "Number of distinct payers per month (exact count distinct)",
        f"SELECT date_trunc('month', {LOCAL}) m, count(DISTINCT payer_id) FROM raw.payment_transaction GROUP BY 1",
        f"SELECT toStartOfMonth(txn_date) m, uniqExact(payer_id) FROM {DB}.fact_payment GROUP BY m"),
    "one_day_failure_rate": (
        "Failure rate by channel on one day (selective filter)",
        "SELECT channel, avg((status <> 'success')::int) FROM raw.payment_transaction "
        "WHERE txn_ts >= '2026-03-15 00:00+02' AND txn_ts < '2026-03-16 00:00+02' GROUP BY channel",
        f"SELECT channel, avg(status != 'success') FROM {DB}.fact_payment WHERE txn_date = '2026-03-15' "
        "GROUP BY channel"),
    "point_lookup_by_id": (
        "Fetch ONE transaction by its id (an OLTP-style query)",
        "SELECT * FROM raw.payment_transaction WHERE txn_id = 300012345",
        f"SELECT * FROM {DB}.fact_payment WHERE txn_id = 300012345"),
    "monthly_value_preaggregated": (
        "Same as the first query, read from the materialized-view summary in ClickHouse",
        f"SELECT date_trunc('month', {LOCAL}) m, channel, count(*), sum(amount_rwf) FROM raw.payment_transaction "
        "WHERE status = 'success' GROUP BY 1, 2",
        f"SELECT toStartOfMonth(txn_date) m, channel, sum(payments), sum(value_rwf) FROM {DB}.agg_payment_daily "
        "WHERE status = 'success' GROUP BY m, channel"),
}


def _time(fn) -> float:
    fn()                                    # warm-up (caches, query plans)
    runs = []
    for _ in range(REPEATS):
        t = time.perf_counter()
        fn()
        runs.append((time.perf_counter() - t) * 1000)
    return statistics.median(runs)


def run(ch, wh: Engine) -> str:
    results = []
    for name, (desc, pg_sql, ch_sql) in QUERIES.items():
        def pg(sql=pg_sql):
            with wh.connect() as conn:
                conn.execute(text(sql)).all()
        pg_ms = _time(pg)
        ch_ms = _time(lambda sql=ch_sql: ch.query_df(sql))
        results.append((name, desc, pg_ms, ch_ms))
        log.info("%-30s PostgreSQL %9.1f ms | ClickHouse %8.1f ms", name, pg_ms, ch_ms)

    with wh.connect() as conn:
        rows = conn.execute(text("SELECT count(*) FROM raw.payment_transaction")).scalar()
        pg_bytes = conn.execute(text("SELECT pg_total_relation_size('raw.payment_transaction')")).scalar()
    ch_bytes = int(ch.query_df(f"SELECT sum(data_compressed_bytes) AS b FROM system.parts WHERE database = '{DB}' "
                               "AND table = 'fact_payment' AND active")["b"].iloc[0])
    lines = [
        "# OLTP vs OLAP benchmark: PostgreSQL vs ClickHouse",
        "",
        f"Generated {datetime.now():%Y-%m-%d %H:%M} on {platform.system()} {platform.release()} · "
        f"{rows:,} payment transactions · median of {REPEATS} runs after a warm-up.",
        "",
        "| Query | What it asks | PostgreSQL (ms) | ClickHouse (ms) | Faster |",
        "|---|---|---:|---:|---|",
    ]
    for name, desc, pg_ms, ch_ms in results:
        faster = f"ClickHouse {pg_ms / ch_ms:.0f}x" if ch_ms < pg_ms else f"PostgreSQL {ch_ms / pg_ms:.1f}x"
        lines.append(f"| `{name}` | {desc} | {pg_ms:,.1f} | {ch_ms:,.1f} | {faster} |")
    lines += [
        "",
        "| Storage for the payments table | Size |",
        "|---|---:|",
        f"| PostgreSQL (table + indexes) | {pg_bytes / 1e6:,.0f} MB |",
        f"| ClickHouse (compressed columns) | {ch_bytes / 1e6:,.0f} MB |",
        "",
        "**Reading the results.** ClickHouse wins the analytical queries because it reads only the columns a "
        "query needs, compressed, and skips blocks using its sorting key (date, channel, institution). "
        "PostgreSQL stays competitive, or wins, on the point lookup: fetching one row by its primary key is "
        "exactly what a row store and a B-tree index are built for. That is why Imari keeps both: PostgreSQL "
        "for transactions and governed tables, ClickHouse for analytics.",
    ]
    out = config.ROOT / "docs" / "benchmarks" / "olap_vs_oltp.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("benchmark written to %s", out)
    return str(out)

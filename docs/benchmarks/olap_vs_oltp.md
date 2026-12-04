# OLTP vs OLAP benchmark: PostgreSQL vs ClickHouse

Generated 2026-12-04 18:05 on Windows 11 · 2,999,971 payment transactions · median of 5 runs after a warm-up.

| Query | What it asks | PostgreSQL (ms) | ClickHouse (ms) | Faster |
|---|---|---:|---:|---|
| `monthly_value_by_channel` | Successful payments: count and value per month and channel (full scan + group by) | 1,120.3 | 55.6 | ClickHouse 20x |
| `top_districts_merchant_2025` | Top 10 districts by merchant payment value in 2025 | 193.5 | 64.1 | ClickHouse 3x |
| `distinct_payers_per_month` | Number of distinct payers per month (exact count distinct) | 1,392.9 | 74.5 | ClickHouse 19x |
| `one_day_failure_rate` | Failure rate by channel on one day (selective filter) | 1.5 | 49.4 | PostgreSQL 31.9x |
| `point_lookup_by_id` | Fetch ONE transaction by its id (an OLTP-style query) | 1.3 | 55.4 | PostgreSQL 42.0x |
| `monthly_value_preaggregated` | Same as the first query, read from the materialized-view summary in ClickHouse | 1,095.4 | 59.8 | ClickHouse 18x |

| Storage for the payments table | Size |
|---|---:|
| PostgreSQL (table + indexes) | 473 MB |
| ClickHouse (compressed columns) | 60 MB |

**Reading the results.** ClickHouse wins the analytical queries because it reads only the columns a query needs, compressed, and skips blocks using its sorting key (date, channel, institution). PostgreSQL stays competitive, or wins, on the point lookup: fetching one row by its primary key is exactly what a row store and a B-tree index are built for. That is why Imari keeps both: PostgreSQL for transactions and governed tables, ClickHouse for analytics.

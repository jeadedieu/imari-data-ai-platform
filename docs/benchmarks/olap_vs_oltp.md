# OLTP vs OLAP benchmark: PostgreSQL vs ClickHouse

Generated 2026-12-04 17:34 on Linux 6.18.44-fc-v1252 · 2,999,969 payment transactions · median of 5 runs after a warm-up.

| Query | What it asks | PostgreSQL (ms) | ClickHouse (ms) | Faster |
|---|---|---:|---:|---|
| `monthly_value_by_channel` | Successful payments: count and value per month and channel (full scan + group by) | 1,101.7 | 65.4 | ClickHouse 17x |
| `top_districts_merchant_2025` | Top 10 districts by merchant payment value in 2025 | 250.7 | 13.0 | ClickHouse 19x |
| `distinct_payers_per_month` | Number of distinct payers per month (exact count distinct) | 1,453.0 | 29.2 | ClickHouse 50x |
| `one_day_failure_rate` | Failure rate by channel on one day (selective filter) | 1.0 | 3.0 | PostgreSQL 3.1x |
| `point_lookup_by_id` | Fetch ONE transaction by its id (an OLTP-style query) | 0.4 | 3.7 | PostgreSQL 9.3x |
| `monthly_value_preaggregated` | Same as the first query, read from the materialized-view summary in ClickHouse | 1,080.7 | 11.7 | ClickHouse 92x |

| Storage for the payments table | Size |
|---|---:|
| PostgreSQL (table + indexes) | 473 MB |
| ClickHouse (compressed columns) | 57 MB |

**Reading the results.** ClickHouse wins the analytical queries because it reads only the columns a query needs, compressed, and skips blocks using its sorting key (date, channel, institution). PostgreSQL stays competitive, or wins, on the point lookup: fetching one row by its primary key is exactly what a row store and a B-tree index are built for. That is why Imari keeps both: PostgreSQL for transactions and governed tables, ClickHouse for analytics.

"""
Data profiling: describe what is actually in each table before writing rules about it.
For every column: row count, nulls, distinct values, min and max, and mean and standard
deviation for numbers. Results are stored in meta.profile_column with a timestamp.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import db

log = logging.getLogger("profile")
NUMERIC = {"integer", "bigint", "smallint", "numeric", "double precision", "real"}
DEFAULT_TABLES = ["raw.returns_submission", "raw.returns_submission_line", "raw.wb_observation",
                  "intermediate.int_returns_wide"]


def profile_table(engine: Engine, table: str, at: datetime) -> pd.DataFrame:
    schema, name = table.split(".")
    with engine.connect() as conn:
        cols = conn.execute(text("""
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema = :s AND table_name = :t AND column_name NOT LIKE '\\_%'
            ORDER BY ordinal_position"""), {"s": schema, "t": name}).all()
        if not cols:
            raise ValueError(f"No such table: {table}")
        parts = ["count(*) AS n"]
        for c, t in cols:
            q = f'"{c}"'
            parts += [f"count({q}) AS \"{c}__nn\"", f"count(DISTINCT {q}) AS \"{c}__d\"",
                      f"min({q})::text AS \"{c}__min\"", f"max({q})::text AS \"{c}__max\""]
            parts += ([f"avg({q})::float AS \"{c}__avg\"", f"stddev({q})::float AS \"{c}__sd\""] if t in NUMERIC
                      else [f"NULL::float AS \"{c}__avg\"", f"NULL::float AS \"{c}__sd\""])
        row = conn.execute(text(f"SELECT {', '.join(parts)} FROM {table}")).mappings().one()
    n = row["n"]
    out = pd.DataFrame([{
        "profiled_at": at, "table_name": table, "column_name": c, "data_type": t, "row_count": n,
        "null_count": n - row[f"{c}__nn"], "null_pct": round(100 * (n - row[f"{c}__nn"]) / n, 2) if n else 0,
        "distinct_count": row[f"{c}__d"], "min_value": row[f"{c}__min"], "max_value": row[f"{c}__max"],
        "mean": row[f"{c}__avg"], "stddev": row[f"{c}__sd"]} for c, t in cols])
    return out


def run(engine: Engine, tables: list[str] | None = None) -> pd.DataFrame:
    at = datetime.now(timezone.utc)
    frames = [profile_table(engine, t, at) for t in (tables or DEFAULT_TABLES)]
    result = pd.concat(frames, ignore_index=True)
    with engine.begin() as conn:
        db.copy_rows(conn, result, "meta.profile_column", list(result.columns))
    for _, r in result[result["null_count"] > 0].iterrows():
        log.info("%-36s %-22s %5.1f%% null", r.table_name, r.column_name, r.null_pct)
    log.info("profiled %d columns in %d tables", len(result), len(frames))
    return result

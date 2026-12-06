"""Database connections and shared loading helpers (COPY, upsert, full refresh)."""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import Engine

from imari import config

log = logging.getLogger("db")


def oltp_engine() -> Engine:
    return create_engine(config.db_url(config.OLTP_DB_NAME))


def warehouse_engine() -> Engine:
    return create_engine(config.db_url(config.WAREHOUSE_DB_NAME))


def api_engine() -> Engine:
    """The data API's connection: the least-privilege imari_api role, not the pipeline's owner role."""
    return create_engine(config.db_url(config.WAREHOUSE_DB_NAME, config.API_DB_USER, config.API_DB_PASSWORD),
                         pool_pre_ping=True)


def run_sql_file(engine: Engine, path: Path) -> None:
    """Run a whole .sql file in one transaction (all statements succeed, or none do)."""
    with engine.begin() as conn:
        # Sent straight to the driver with no parameters, so '%' in SQL (e.g. in a
        # PL/pgSQL RAISE message) isn't mistaken for a placeholder.
        with conn.connection.driver_connection.cursor() as cur:
            cur.execute(path.read_text(encoding="utf-8"))


def copy_rows(conn: Connection, df: pd.DataFrame, table: str, cols: list[str]) -> None:
    """Bulk-load with PostgreSQL COPY: far faster than one INSERT per row."""
    raw = conn.connection.driver_connection
    data = df[cols].astype(object).where(df[cols].notna(), None)
    with raw.cursor() as cur, cur.copy(f"COPY {table} ({', '.join(cols)}) FROM STDIN") as copy:
        for row in data.itertuples(index=False, name=None):
            copy.write_row(row)


def upsert(engine: Engine, df: pd.DataFrame, table: str, key: list[str], source: str,
           newer_when: str | None = None) -> tuple[int, int]:
    """
    Idempotent load: insert new keys, update existing ones (only when `newer_when` is true,
    if given). Loading the same batch twice changes nothing. Returns (inserted, updated).
    """
    if df.empty:
        log.info("%s: nothing to load", source)
        return 0, 0
    cols = list(df.columns)
    tmp = "tmp_" + table.replace(".", "_")
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in key)
    where = f"WHERE {newer_when}" if newer_when else ""
    conflict = f"DO UPDATE SET {updates}, _loaded_at = now() {where}" if updates else "DO NOTHING"
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TEMP TABLE {tmp} (LIKE {table} INCLUDING DEFAULTS) ON COMMIT DROP"))
        copy_rows(conn, df, tmp, cols)
        flags = conn.execute(text(f"""
            INSERT INTO {table} ({', '.join(cols)})
            SELECT DISTINCT ON ({', '.join(key)}) {', '.join(cols)} FROM {tmp}
            ORDER BY {', '.join(key)}
            ON CONFLICT ({', '.join(key)}) {conflict}
            RETURNING (xmax = 0) AS inserted
        """)).scalars().all()
        inserted, updated = sum(flags), len(flags) - sum(flags)
        log_load(conn, source, "upsert", len(df), inserted, updated)
    log.info("%s: %d received -> %d inserted, %d updated, %d unchanged",
             source, len(df), inserted, updated, len(df) - inserted - updated)
    return inserted, updated


def full_refresh(engine: Engine, df: pd.DataFrame, table: str, source: str) -> None:
    """Small reference tables: replace everything in one transaction."""
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {table}"))
        copy_rows(conn, df, table, list(df.columns))
        log_load(conn, source, "full_refresh", len(df), len(df), None)
    log.info("%s: full refresh, %d rows", source, len(df))


def log_load(conn: Connection, source: str, strategy: str, received: int,
             inserted: int | None, updated: int | None, detail: str | None = None) -> None:
    conn.execute(text("""
        INSERT INTO meta.load_log (source, strategy, rows_received, rows_inserted, rows_updated, detail)
        VALUES (:s, :st, :r, :i, :u, :d)"""),
        {"s": source, "st": strategy, "r": received, "i": inserted, "u": updated, "d": detail})

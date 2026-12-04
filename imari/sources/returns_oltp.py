"""
Extract from the returns system (OLTP database) into the warehouse raw layer.

Three strategies, each suited to its table:
  * reference tables (institutions, items, periods)  -> full refresh: small, rarely change
  * submissions + lines -> incremental on updated_at, with a 1-hour overlap (a row can
    change after it's created: 'current' becomes 'superseded')
  * events -> incremental on event_id: the table is append-only, so "every id above the
    highest one I have" is exact and needs no overlap
"""
from __future__ import annotations

import logging
from datetime import timedelta

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import db

log = logging.getLogger("returns")
SOURCE = "returns_oltp"
OVERLAP = timedelta(hours=1)


def _read(engine: Engine, sql: str, params: dict | None = None) -> pd.DataFrame:
    # numpy_nullable keeps whole-number columns as integers even when some values are
    # missing (plain pandas would turn 1 into 1.0, which PostgreSQL rejects for bigint).
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn, params=params, dtype_backend="numpy_nullable")


def load_reference(oltp: Engine, wh: Engine) -> None:
    for table, cols in {
        "institution": "institution_id, code, name, institution_type, licensed_on, is_active, updated_at",
        "report_item": "item_code, name, description, category, unit, can_be_negative, is_required",
        "reporting_period": "period_start, period_end, due_date",
    }.items():
        df = _read(oltp, f"SELECT {cols} FROM {table}")
        df["_source"] = SOURCE
        db.full_refresh(wh, df, f"raw.returns_{table}", f"returns.{table}")


def load_submissions(oltp: Engine, wh: Engine) -> None:
    with wh.connect() as conn:
        latest = conn.execute(text("SELECT max(updated_at) FROM raw.returns_submission")).scalar()
    since = (latest - OVERLAP) if latest is not None else pd.Timestamp("1900-01-01", tz="UTC")
    log.info("submissions: watermark -> changes since %s", since)

    subs = _read(oltp, "SELECT * FROM submission WHERE updated_at >= :since ORDER BY updated_at",
                 {"since": since})
    lines = _read(oltp, """
        SELECT l.* FROM submission_line l JOIN submission s USING (submission_id)
        WHERE s.updated_at >= :since""", {"since": since})
    subs["_source"] = lines["_source"] = SOURCE
    # Header first, then lines: a line never arrives before its submission.
    db.upsert(wh, subs, "raw.returns_submission", ["submission_id"], "returns.submission",
              newer_when="raw.returns_submission.updated_at < EXCLUDED.updated_at")
    db.upsert(wh, lines, "raw.returns_submission_line", ["submission_id", "item_code"],
              "returns.submission_line", newer_when="raw.returns_submission_line.value IS DISTINCT FROM EXCLUDED.value")


def load_events(oltp: Engine, wh: Engine) -> None:
    with wh.connect() as conn:
        last_id = conn.execute(text("SELECT coalesce(max(event_id), 0) FROM raw.returns_submission_event")).scalar()
    events = _read(oltp, "SELECT * FROM submission_event WHERE event_id > :id ORDER BY event_id", {"id": last_id})
    events["_source"] = SOURCE
    db.upsert(wh, events, "raw.returns_submission_event", ["event_id"], "returns.submission_event")


def extract_and_load(oltp: Engine, wh: Engine) -> None:
    load_reference(oltp, wh)
    load_submissions(oltp, wh)
    load_events(oltp, wh)

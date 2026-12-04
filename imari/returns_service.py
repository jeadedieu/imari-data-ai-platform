"""
The returns system's application logic: how a submission is saved.

This is what OLTP means in practice: many small, concurrent writes that must
never leave the database half-updated. Saving a return is ONE transaction:

    1. lock the institution's current version for that period (if any)
    2. mark it 'superseded'
    3. insert the new header with version + 1
    4. insert every line
    5. record an event

If anything fails (e.g. the database trigger rejects a negative loan figure),
everything rolls back, and a separate 'rejected' event is recorded.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError


class SubmissionRejected(Exception):
    """The database refused the return; nothing was saved."""


def submit_return(engine: Engine, institution_code: str, period_start: date, lines: dict[str, float],
                  submitted_at: datetime, submitted_by: str) -> int:
    """Save one return (header + lines) atomically. Returns the new submission_id."""
    try:
        with engine.begin() as conn:
            inst_id = conn.execute(text("SELECT institution_id FROM institution WHERE code = :c"),
                                   {"c": institution_code}).scalar_one()
            # FOR UPDATE locks the current row, so two simultaneous resubmissions
            # can't both think they are "version 2".
            current = conn.execute(text("""
                SELECT submission_id, version FROM submission
                WHERE institution_id = :i AND period_start = :p AND status = 'current'
                FOR UPDATE"""), {"i": inst_id, "p": period_start}).first()
            version = 1
            if current:
                conn.execute(text("""
                    UPDATE submission SET status = 'superseded', updated_at = :t
                    WHERE submission_id = :s"""), {"t": submitted_at, "s": current.submission_id})
                version = current.version + 1
            sub_id = conn.execute(text("""
                INSERT INTO submission (institution_id, period_start, version, status,
                                        submitted_at, submitted_by, updated_at)
                VALUES (:i, :p, :v, 'current', :t, :by, :t)
                RETURNING submission_id"""),
                {"i": inst_id, "p": period_start, "v": version, "t": submitted_at, "by": submitted_by}
            ).scalar_one()
            conn.execute(text("INSERT INTO submission_line (submission_id, item_code, value) "
                              "VALUES (:s, :item, :value)"),
                         [{"s": sub_id, "item": k, "value": v} for k, v in lines.items()])
            conn.execute(text("""
                INSERT INTO submission_event (institution_id, period_start, event_type, submission_id, occurred_at)
                VALUES (:i, :p, :e, :s, :t)"""),
                {"i": inst_id, "p": period_start, "e": "resubmitted" if current else "submitted",
                 "s": sub_id, "t": submitted_at})
            return sub_id
    except DBAPIError as exc:
        reason = str(exc.orig).splitlines()[0] if exc.orig else str(exc)
        with engine.begin() as conn:   # a NEW transaction: the failed one was rolled back
            conn.execute(text("""
                INSERT INTO submission_event (institution_id, period_start, event_type, detail, occurred_at)
                SELECT institution_id, :p, 'rejected', :d, :t FROM institution WHERE code = :c"""),
                {"p": period_start, "d": reason[:500], "t": submitted_at, "c": institution_code})
        raise SubmissionRejected(reason) from exc

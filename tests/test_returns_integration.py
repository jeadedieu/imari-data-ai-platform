"""
Integration tests against REAL PostgreSQL databases.

SAFETY: they create and empty tables, so they only run when BOTH database names end
in "_test" (OLTP_DB_NAME=returns_test, WAREHOUSE_DB_NAME=imari_test); otherwise skipped.
"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from imari import config, db
from imari.returns_service import SubmissionRejected, submit_return
from imari.sources import returns_oltp
from simulator import bank_returns as sim

pytestmark = pytest.mark.integration
T0 = datetime(2026, 2, 10, 9, 0, tzinfo=timezone(timedelta(hours=2)))
PERIOD = date(2026, 1, 1)
LINES = {"TOTAL_ASSETS": 100.0, "TOTAL_LOANS": 60.0, "NPL": 3.0, "LIQUID_ASSETS": 25.0, "TOTAL_DEPOSITS": 70.0,
         "TOTAL_LIABILITIES": 86.0, "TOTAL_EQUITY": 14.0, "TIER1_CAPITAL": 12.0, "RISK_WEIGHTED_ASSETS": 65.0,
         "NET_INCOME": -0.5}


@pytest.fixture(scope="module")
def engines():
    if not (config.OLTP_DB_NAME.endswith("_test") and config.WAREHOUSE_DB_NAME.endswith("_test")):
        pytest.skip("integration tests only run against *_test databases")
    try:
        oltp, wh = db.oltp_engine(), db.warehouse_engine()
        sim.ensure_reference_data(oltp, date(2026, 3, 31))
        db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "001_raw.sql")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test databases not reachable: {exc}")
    return oltp, wh


@pytest.fixture(autouse=True)
def clean(engines):
    oltp, wh = engines
    with oltp.begin() as c:
        c.execute(text("TRUNCATE submission_event, submission_line, submission RESTART IDENTITY CASCADE"))
    with wh.begin() as c:
        c.execute(text("TRUNCATE raw.returns_submission, raw.returns_submission_line, "
                       "raw.returns_submission_event, meta.load_log"))


def scalar(engine, sql):
    with engine.connect() as c:
        return c.execute(text(sql)).scalar()


def test_resubmission_creates_a_new_version_and_supersedes_the_old(engines):
    oltp, _ = engines
    first = submit_return(oltp, "B001", PERIOD, LINES, T0, "tester")
    second = submit_return(oltp, "B001", PERIOD, {**LINES, "NPL": 4.0}, T0 + timedelta(days=2), "tester")
    with oltp.connect() as c:
        rows = dict(c.execute(text("SELECT submission_id, status FROM submission")).all())
    assert rows == {first: "superseded", second: "current"}


def test_rejected_return_saves_nothing_but_logs_the_rejection(engines):
    oltp, _ = engines
    with pytest.raises(SubmissionRejected, match="cannot be negative"):
        submit_return(oltp, "B001", PERIOD, {**LINES, "TOTAL_LOANS": -1.0}, T0, "tester")
    assert scalar(oltp, "SELECT count(*) FROM submission") == 0          # no half-saved header
    assert scalar(oltp, "SELECT count(*) FROM submission_line") == 0
    assert scalar(oltp, "SELECT event_type FROM submission_event") == "rejected"


def test_net_income_may_be_negative(engines):
    oltp, _ = engines
    submit_return(oltp, "B001", PERIOD, LINES, T0, "tester")             # NET_INCOME = -0.5
    assert scalar(oltp, "SELECT count(*) FROM submission_line") == len(LINES)


def test_incremental_load_picks_up_a_later_resubmission(engines):
    oltp, wh = engines
    first = submit_return(oltp, "B001", PERIOD, LINES, T0, "tester")
    returns_oltp.extract_and_load(oltp, wh)
    assert scalar(wh, f"SELECT status FROM raw.returns_submission WHERE submission_id = {first}") == "current"

    submit_return(oltp, "B001", PERIOD, {**LINES, "NPL": 4.0}, T0 + timedelta(days=3), "tester")
    returns_oltp.extract_and_load(oltp, wh)
    assert scalar(wh, f"SELECT status FROM raw.returns_submission WHERE submission_id = {first}") == "superseded"
    assert scalar(wh, "SELECT count(*) FROM raw.returns_submission") == 2
    assert scalar(wh, "SELECT count(*) FROM raw.returns_submission_event") == 2


def test_loading_twice_changes_nothing(engines):
    oltp, wh = engines
    submit_return(oltp, "B002", PERIOD, LINES, T0, "tester")
    returns_oltp.extract_and_load(oltp, wh)
    before = scalar(wh, "SELECT count(*) FROM raw.returns_submission_line")
    returns_oltp.extract_and_load(oltp, wh)
    assert scalar(wh, "SELECT count(*) FROM raw.returns_submission_line") == before == len(LINES)

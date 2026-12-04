"""
ClickHouse publishing, tested against a real ClickHouse engine (see the clickhouse fixture
in conftest.py). Also needs the PostgreSQL *_test warehouse; skipped otherwise.
"""
from datetime import date

import pytest
from sqlalchemy import text

from imari import config, db
from imari.olap import publish
from simulator import payments as sim
from tests.conftest import fresh_clickhouse

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def ch(clickhouse):
    return fresh_clickhouse(clickhouse)


@pytest.fixture(scope="module")
def wh(ch):
    if not config.WAREHOUSE_DB_NAME.endswith("_test"):
        pytest.skip("integration tests only run against a *_test warehouse")
    engine = db.warehouse_engine()
    db.run_sql_file(engine, config.SQL_DIR / "warehouse" / "001_raw.sql")
    db.run_sql_file(engine, config.SQL_DIR / "warehouse" / "003_payments.sql")
    with engine.begin() as c:
        c.execute(text("TRUNCATE raw.payment_transaction"))
    for i, m in enumerate([date(2022, 1, 1), date(2022, 2, 1), date(2022, 3, 1)]):
        sim.write_month(engine, sim.generate_month(i, m, 3000), m)
    publish.ensure_schema(ch)
    return engine


def totals(ch):
    return ch.query_df(f"SELECT count() AS n, sum(amount_rwf) AS v FROM {publish.DB}.fact_payment").iloc[0]


def agg_totals(ch):
    return ch.query_df(f"SELECT sum(payments) AS n, sum(value_rwf) AS v FROM {publish.DB}.agg_payment_daily").iloc[0]


def test_empty_result_still_has_its_columns(ch, wh):
    """Regression: the driver returns an empty result with no columns; the first publish crashed on it."""
    df = ch.query_df(f"SELECT txn_id AS id, amount_rwf AS amount FROM {publish.DB}.fact_payment WHERE 0")
    assert df.empty and list(df.columns) == ["id", "amount"]


def test_schema_is_built_in_the_configured_database(ch, wh):
    """Regression: the DDL once hard-coded 'analytics', so test tables landed in the real database."""
    tables = set(ch.query_df(f"SELECT name FROM system.tables WHERE database = '{publish.DB}'")["name"])
    assert {"fact_payment", "agg_payment_daily", "mv_payment_daily", "dim_date", "publish_log"} <= tables


def test_first_publish_copies_every_month_and_reconciles(ch, wh):
    assert publish.publish_payments(ch, wh) == 3
    assert int(totals(ch).n) == 9000


def test_second_publish_has_nothing_to_do(ch, wh):
    assert publish.publish_payments(ch, wh) == 0


def test_a_lost_month_is_detected_and_only_it_is_republished(ch, wh):
    ch.command(f"ALTER TABLE {publish.DB}.fact_payment DROP PARTITION 202202")
    assert int(totals(ch).n) == 6000
    assert publish.publish_payments(ch, wh) == 1
    assert int(totals(ch).n) == 9000


def test_full_republish_does_not_double_count_the_summary(ch, wh):
    before = agg_totals(ch)
    publish.publish_payments(ch, wh, full=True)
    after = agg_totals(ch)
    assert int(after.n) == int(before.n) == 9000          # the MV target was cleared per partition too
    assert float(after.v) == pytest.approx(float(totals(ch).v))


def test_publish_log_records_every_month(ch, wh):
    log = ch.query_df(f"SELECT reconciled FROM {publish.DB}.publish_log")
    assert len(log) >= 3 and log.reconciled.all()


def test_payer_ids_are_pseudonymised_consistently(ch, wh):
    """Raw ids never reach ClickHouse, the same payer always gets the same pseudonym (across
    months), and counting distinct payers gives exactly the same answer as on the raw ids."""
    with wh.connect() as c:
        pg = c.execute(text("SELECT count(DISTINCT payer_id), max(payer_id) FROM raw.payment_transaction")).one()
    df = ch.query_df(f"SELECT uniqExact(payer_id) AS n, min(payer_id) AS lo FROM {publish.DB}.fact_payment")
    assert int(df.n.iloc[0]) == pg[0]                 # no collisions
    assert int(df.lo.iloc[0]) > pg[1]                 # no raw id survived
    again = ch.query_df(f"SELECT count() AS n FROM (SELECT payer_id FROM {publish.DB}.fact_payment "
                        f"GROUP BY payer_id HAVING uniqExact(toYYYYMM(txn_date)) > 1)")
    assert int(again.n.iloc[0]) > 0                   # repeat payers keep their pseudonym across months


def test_old_schema_is_migrated_and_flagged_for_republishing(ch, wh):
    fresh_clickhouse(ch)
    ch.command(f"CREATE DATABASE {publish.DB}")
    old_ddl = (config.SQL_DIR / "clickhouse" / "001_analytics.sql").read_text(encoding="utf-8")
    old_ddl = old_ddl.replace("payer_id           UInt64,", "payer_id           UInt32,")
    for stmt in old_ddl.replace("{db}", publish.DB).split("\n;"):
        body = "\n".join(ln for ln in stmt.splitlines() if not ln.strip().startswith("--")).strip()
        if body:
            ch.command(body)
    assert publish.ensure_schema(ch) is True          # UInt32 found: republish everything
    assert publish.ensure_schema(ch) is False         # already migrated: nothing to do
    t = ch.query_df(f"SELECT type FROM system.columns WHERE database = '{publish.DB}' "
                    f"AND table = 'fact_payment' AND name = 'payer_id'")
    assert t.type.iloc[0] == "UInt64"

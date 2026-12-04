"""
ClickHouse publishing, tested against a real ClickHouse engine:
  * a running server if CLICKHOUSE_DB ends in "_test" (e.g. your Docker ClickHouse), or
  * the in-process engine (chdb) where it is installed (Linux/macOS, and CI).
Both go through the same driver (clickhouse-connect) and the same imari.olap.ch wrapper.
Also needs the PostgreSQL *_test warehouse; skipped otherwise.
"""
import os
import tempfile
from datetime import date

import pytest
from sqlalchemy import text

from imari import config, db
from imari.olap import publish
from simulator import payments as sim

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def ch():
    if config.CLICKHOUSE_DB.endswith("_test") and os.environ.get("CLICKHOUSE_TEST_SERVER"):
        from imari.olap.ch import connect
        client = connect()
        client.command(f"DROP DATABASE IF EXISTS {config.CLICKHOUSE_DB}")
        return client
    try:
        import chdb  # noqa: F401
    except ImportError:
        pytest.skip("no ClickHouse available (set CLICKHOUSE_TEST_SERVER=1 and CLICKHOUSE_DB=analytics_test)")
    from imari.olap.ch import connect_embedded
    return connect_embedded(tempfile.mkdtemp())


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

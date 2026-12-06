"""Shared test fixtures."""
import os
import tempfile
from datetime import date

import pytest

from imari import config


@pytest.fixture(scope="session")
def clickhouse():
    """ONE ClickHouse for the whole test session (the in-process engine allows one per process):
      * a running server if CLICKHOUSE_TEST_SERVER is set and CLICKHOUSE_DB ends in "_test", or
      * the in-process engine (chdb) where it is installed (Linux/macOS, and CI).
    Both go through the same driver (clickhouse-connect) and the same imari.olap.ch wrapper.
    Each test module starts from an empty database with fresh_clickhouse()."""
    if os.environ.get("CLICKHOUSE_TEST_SERVER"):
        if not config.CLICKHOUSE_DB.endswith("_test"):
            pytest.skip("CLICKHOUSE_TEST_SERVER needs CLICKHOUSE_DB ending in _test (it gets dropped)")
        from imari.olap.ch import connect
        return connect()
    try:
        import chdb  # noqa: F401
    except ImportError:
        pytest.skip("no ClickHouse available (set CLICKHOUSE_TEST_SERVER=1 and CLICKHOUSE_DB=analytics_test)")
    from imari.olap.ch import connect_embedded
    return connect_embedded(tempfile.mkdtemp())


def fresh_clickhouse(ch):
    ch.command(f"DROP DATABASE IF EXISTS {config.CLICKHOUSE_DB}")
    return ch


PLATFORM_UNTIL = date(2023, 6, 30)


@pytest.fixture(scope="session")
def certified_platform():
    """A small but complete warehouse for the API and agent tests: returns loaded from the OLTP
    simulator, quality-checked, certified marts built, catalogue harvested, documents indexed
    (offline hashing embedder). Built once per test session; needs the *_test databases."""
    if not (config.OLTP_DB_NAME.endswith("_test") and config.WAREHOUSE_DB_NAME.endswith("_test")):
        pytest.skip("integration tests only run against *_test databases")
    from sqlalchemy import text

    from imari import db, pipeline, transform
    from imari.governance import catalog
    from imari.quality import engine as dq
    from imari.rag import embed, ingest
    from imari.sources import returns_oltp
    from simulator import bank_returns as sim

    oltp, wh = db.oltp_engine(), db.warehouse_engine()
    sim.ensure_reference_data(oltp, PLATFORM_UNTIL)
    with oltp.begin() as c:
        c.execute(text("TRUNCATE submission_event, submission_line, submission RESTART IDENTITY CASCADE"))
    pipeline.setup(wh)
    with wh.begin() as c:
        c.execute(text("TRUNCATE raw.returns_submission, raw.returns_submission_line, raw.returns_submission_event"))
    for e in sim.build_events(PLATFORM_UNTIL):
        if e.issue != "missing":
            try:
                sim.submit_return(oltp, e.code, e.period, e.lines, e.at, e.by)
            except sim.SubmissionRejected:
                pass
    returns_oltp.extract_and_load(oltp, wh)
    assert transform.run_dbt(["build", "--quiet", "--exclude", "marts"])
    dq.run(wh)
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    assert transform.run_dbt(["parse", "--quiet"])
    catalog.write(wh, catalog.build(wh))
    ingest.ingest(wh, embed.HashingEmbedder())
    return wh

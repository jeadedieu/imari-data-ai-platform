"""Shared test fixtures."""
import os
import tempfile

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

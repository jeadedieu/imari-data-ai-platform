"""
A small ClickHouse client wrapper. The project only needs three operations, so it
talks to ClickHouse through this interface (and tests can swap in an in-process engine).
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from imari import config


class ClickHouse:
    """Talks to a ClickHouse server over HTTP (port 8123) using clickhouse-connect."""

    def __init__(self, client):
        self.client = client

    def command(self, sql: str) -> None:
        self.client.command(sql)

    def query_df(self, sql: str) -> pd.DataFrame:
        df = self.client.query_df(sql)
        if df.columns.empty:
            # clickhouse-connect returns an empty result with NO columns, so code that
            # reads df["rows"] would crash on an empty table (e.g. the very first publish).
            # Ask ClickHouse for the result's column names instead.
            names = [row[0] for row in self.client.query(f"DESCRIBE ({sql})").result_rows]
            df = pd.DataFrame(columns=names)
        return df

    def insert_csv(self, table: str, columns: list[str], data: bytes) -> None:
        """Stream CSV straight into a table: ClickHouse parses it with the table's own types."""
        self.client.raw_insert(table, columns, insert_block=data, fmt="CSV",
                               settings={"input_format_csv_empty_as_default": 0})


def connect() -> ClickHouse:
    import clickhouse_connect
    client = clickhouse_connect.get_client(host=config.CLICKHOUSE_HOST, port=config.CLICKHOUSE_PORT,
                                           username=config.CLICKHOUSE_USER, password=config.CLICKHOUSE_PASSWORD)
    return ClickHouse(client)


def connect_embedded(path: str) -> ClickHouse:
    """The same driver (clickhouse-connect) over an in-process engine (chdb): used by tests
    where no server runs. Linux/macOS only; chdb has no Windows build."""
    import clickhouse_connect
    return ClickHouse(clickhouse_connect.get_client(interface="chdb", path=path))


def run_sql_file(ch, path: Path, database: str | None = None) -> None:
    """Run a .sql file whose statements are separated by a line holding only ';'.
    Every {db} in the file becomes the target database, so the same DDL builds
    the real database and the test database."""
    sql = path.read_text(encoding="utf-8").replace("{db}", database or config.CLICKHOUSE_DB)
    for statement in sql.split("\n;"):
        body = "\n".join(line for line in statement.splitlines() if not line.strip().startswith("--")).strip()
        if body:
            ch.command(body)

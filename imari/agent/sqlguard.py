"""
SQL guard for the agent: the model writes SQL, but nothing reaches the database unchecked.

The query is PARSED (sqlglot), not pattern-matched, and must pass every check:
  1. exactly one statement, and it is a SELECT (no INSERT/UPDATE/DELETE/DDL, no SELECT INTO,
     no FOR UPDATE locks)
  2. it reads only certified datasets (mart.*) that the user may see
  3. it uses only columns the user may see (SELECT * only when nothing is hidden)
  4. it calls only allow-listed functions (no pg_read_file, pg_sleep, dblink, set_config, ...)
Then it is REWRITTEN:
  5. for row-filtered users (a bank's own staff), every dataset is replaced by a subquery filtered
     to their institution, so no JOIN, UNION or subquery can reach other banks' rows
  6. wrapped in a row limit
And EXECUTED in a read-only transaction, with a statement timeout, as a database role that can
read the certified marts and nothing else. Even if checks 1-5 had a bug, the database refuses.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

import sqlglot
from sqlalchemy.engine import Engine
from sqlglot import exp

from imari import config

ALLOWED_FUNCTIONS = {
    "avg", "count", "sum", "min", "max", "round", "abs", "coalesce", "nullif", "greatest", "least",
    "date_trunc", "date_part", "extract", "to_char", "lower", "upper", "length", "concat", "trim",
    "stddev", "stddev_samp", "variance", "percentile_cont", "percentile_disc", "median",
    "lag", "lead", "row_number", "rank", "dense_rank", "first_value", "last_value", "ntile",
    "make_date", "age", "now", "current_date", "floor", "ceil", "ceiling", "sqrt", "power", "ln", "exp",
    "string_agg", "array_agg", "bool_and", "bool_or", "corr", "regr_slope",
}
_FORBIDDEN_NAMES = ("Insert", "Update", "Delete", "Drop", "Create", "Alter", "AlterTable", "Command", "Merge",
                    "TruncateTable", "Copy", "Transaction", "Commit", "Rollback", "Set", "Use", "Lock", "Into",
                    "Grant", "Revoke")
FORBIDDEN = tuple(getattr(exp, n) for n in _FORBIDDEN_NAMES if hasattr(exp, n))
QUERY_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except)


class SQLRejected(ValueError):
    """The query was refused; the message tells the model what to fix."""


@dataclass
class DatasetAccess:
    columns: set[str]          # columns this user may see
    has_hidden: bool           # some columns are hidden from this user
    row_filter: str | None     # column to filter on for this user (institution_code), if applicable


def guard(sql: str, datasets: dict[str, DatasetAccess], filter_value: str | None = None,
          max_rows: int = 200) -> str:
    """Validate and rewrite the model's SQL. Returns the SQL to execute, or raises SQLRejected."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except sqlglot.errors.ParseError as exc:
        raise SQLRejected(f"the SQL could not be parsed: {str(exc).splitlines()[0][:200]}") from None
    if len(statements) != 1:
        raise SQLRejected("send exactly one SQL statement")
    tree = statements[0]
    if not isinstance(tree, QUERY_TYPES):
        raise SQLRejected("only SELECT queries are allowed (the agent is read-only)")
    for node in tree.walk():
        if isinstance(node, exp.Select) and node.args.get("into"):
            raise SQLRejected("SELECT INTO is not allowed: read-only SELECT queries only")
        if isinstance(node, FORBIDDEN):
            raise SQLRejected(f"{type(node).__name__.upper()} is not allowed: read-only SELECT queries only")
        if isinstance(node, exp.Select) and node.args.get("locks"):
            raise SQLRejected("row locks (FOR UPDATE / FOR SHARE) are not allowed")

    ctes = {c.alias_or_name for c in tree.find_all(exp.CTE)}
    used: dict[str, DatasetAccess] = {}
    for t in tree.find_all(exp.Table):
        if not t.db and t.name in ctes:
            continue
        if t.catalog or (t.db and t.db != "mart"):
            raise SQLRejected(f"only certified datasets can be queried (e.g. mart.dim_institution); "
                              f"{t.sql('postgres')} is not one")
        if t.name not in datasets:
            raise SQLRejected(f"dataset {t.name!r} is unknown or not available to you; call list_datasets")
        used[t.name] = datasets[t.name]

    for f in tree.find_all(exp.Anonymous):
        if str(f.name).lower() not in ALLOWED_FUNCTIONS:
            raise SQLRejected(f"function {f.name}() is not allowed")

    aliases = {a.alias for a in tree.find_all(exp.Alias) if a.alias}
    aliases |= {col.name for cte in tree.find_all(exp.CTE) for col in (cte.args.get("alias").columns
                                                                     if cte.args.get("alias") else [])}
    visible = set().union(*(d.columns for d in used.values())) if used else set()
    for c in tree.find_all(exp.Column):
        if c.name and c.name not in visible and c.name not in aliases and c.name not in ctes:
            raise SQLRejected(f"column {c.name!r} is unknown or not available to you")
    if tree.find(exp.Star) and any(d.has_hidden for d in used.values()):
        raise SQLRejected("some columns are hidden from you: list the columns you need instead of *")

    # Row-level security: every reference to a filtered dataset becomes a filtered subquery.
    for t in list(tree.find_all(exp.Table)):
        if (not t.db and t.name in ctes) or t.name not in used:
            continue
        access = used[t.name]
        if access.row_filter:
            if filter_value is None:
                raise SQLRejected("row filter configured without a value")  # fail closed
            sub = (exp.select("*").from_(exp.table_(t.name, db="mart"))
                   .where(exp.column(access.row_filter).eq(exp.Literal.string(filter_value))))
            t.replace(exp.Subquery(this=sub, alias=exp.TableAlias(this=exp.to_identifier(t.alias_or_name))))
        else:
            t.set("db", exp.to_identifier("mart"))
    return f"SELECT * FROM ({tree.sql(dialect='postgres')}) AS agent_query LIMIT {int(max_rows) + 1}"


def _jsonable(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dt.date | dt.datetime):
        return v.isoformat()
    return v


def execute(engine: Engine, safe_sql: str, max_rows: int = 200, timeout_ms: int = 5000) -> tuple[list, list, bool]:
    """Run guarded SQL: read-only transaction, statement timeout, as the marts-only reader role.
    Returns (columns, rows, truncated)."""
    role = '"' + config.AGENT_DB_ROLE.replace('"', '""') + '"'
    with engine.begin() as conn:
        cur = conn.connection.driver_connection.cursor()     # no bind-parameter parsing of the SQL text
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        cur.execute(f"SET LOCAL ROLE {role}")
        cur.execute(safe_sql)
        columns = [d.name for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
    return columns, [[_jsonable(v) for v in r] for r in rows[:max_rows]], len(rows) > max_rows

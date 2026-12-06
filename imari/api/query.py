"""
Reading a dataset safely.

No SQL is ever built by pasting text from the request:
  * table and column NAMES must come from the catalogue (an allow-list), and are then used
    through SQLAlchemy's reflected Table objects, never as raw strings
  * filter VALUES are converted to the column's Python type and sent as bound parameters
  * every query is ordered by the dataset's grain, so paging is stable, and size-limited
Defence in depth: even if this layer had a bug, the API's database role can only read the
certified marts (see admin.ensure_api_role).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation

from sqlalchemy import MetaData, Table, and_, select, true
from sqlalchemy.engine import Engine

from imari.api.access import Dataset

OPERATORS = {
    "eq": lambda c, v: c == v, "ne": lambda c, v: c != v,
    "gt": lambda c, v: c > v, "gte": lambda c, v: c >= v,
    "lt": lambda c, v: c < v, "lte": lambda c, v: c <= v,
}
RESERVED = {"limit", "offset", "columns", "filter"}


class QueryError(ValueError):
    """A problem with the caller's request (reported as HTTP 422)."""


_tables: dict[tuple[int, str], Table] = {}


def _table(engine: Engine, asset_id: str) -> Table:
    key = (id(engine), asset_id)
    if key not in _tables:
        schema, name = asset_id.split(".", 1)
        _tables[key] = Table(name, MetaData(), schema=schema, autoload_with=engine)
    return _tables[key]


def _convert(value: str, column) -> object:
    try:
        kind = column.type.python_type
    except NotImplementedError:
        return value
    try:
        if kind is bool:
            if value.lower() not in ("true", "false"):
                raise ValueError
            return value.lower() == "true"
        if kind is dt.date:
            return dt.date.fromisoformat(value)
        if kind is dt.datetime:
            return dt.datetime.fromisoformat(value)
        if kind is Decimal:
            return Decimal(value)
        return kind(value)
    except (ValueError, InvalidOperation) as exc:
        raise QueryError(f"{column.name}: {value!r} is not a valid {kind.__name__}") from exc


def parse_filter_param(values: list[str] | None) -> list[tuple[str, str]]:
    """'institution_code:eq:B003' -> ('institution_code__eq', 'B003'); 'institution_code:B003' -> eq."""
    out = []
    for v in values or []:
        parts = v.split(":", 2)
        if len(parts) == 3 and parts[1] in OPERATORS:
            out.append((f"{parts[0]}__{parts[1]}", parts[2]))
        elif len(parts) >= 2:
            out.append((parts[0], v.split(":", 1)[1]))
        else:
            raise QueryError(f"filter {v!r}: use column:operator:value, e.g. institution_code:eq:B001")
    return out


def fetch(engine: Engine, ds: Dataset, allowed: list[str], params: list[tuple[str, str]],
          row_filter: tuple[str, str] | None, limit: int, offset: int,
          wanted: list[str] | None = None) -> tuple[list[str], list[dict], bool]:
    """Returns (columns, rows, has_more). `allowed` = the columns this caller may see."""
    table = _table(engine, ds.asset_id)
    columns = wanted or allowed
    if bad := [c for c in columns if c not in allowed]:
        raise QueryError(f"unknown or not permitted column(s): {', '.join(sorted(bad))}")

    conditions = []
    for key, value in params:
        if key in RESERVED:
            continue
        name, _, op = key.partition("__")
        op = op or "eq"
        if name not in allowed:            # includes columns hidden from this caller
            raise QueryError(f"unknown or not permitted filter column: {name}")
        if op not in OPERATORS:
            raise QueryError(f"unknown operator {op!r}; use one of {', '.join(OPERATORS)}")
        col = table.c[name]
        conditions.append(OPERATORS[op](col, _convert(value, col)))
    if row_filter:                         # row-level security, added last, cannot be overridden
        name, value = row_filter
        conditions.append(table.c[name] == value)

    order = [table.c[g] for g in ds.grain if g in table.c] or [table.c[columns[0]]]
    stmt = (select(*[table.c[c] for c in columns]).where(and_(true(), *conditions))
            .order_by(*order).limit(limit + 1).offset(offset))
    with engine.connect() as conn:
        rows = [dict(r) for r in conn.execute(stmt).mappings()]
    return columns, rows[:limit], len(rows) > limit

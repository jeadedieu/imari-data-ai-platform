"""
The agent's tools. Every tool runs AS THE USER who asked: the agent never has more rights than its
user (no "confused deputy"). All tools are read-only; their output goes back to the model as data.

  list_datasets      certified datasets and columns this user may see, with meaning (from the catalogue)
  run_sql            a read-only SELECT on those datasets, through the SQL guard
  search_documents   policy passages this user may read (the Phase 6 retriever)
  glossary           the agreed definition and formula of a business term
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari.agent import sqlguard
from imari.api import access
from imari.api.access import Principal
from imari.rag import search as rag_search

MAX_ROWS_TO_MODEL = 60
MAX_OBSERVATION_CHARS = 6000

SPECS = {
    "list_datasets": {"input": {}, "does": "List the certified datasets you may query, with their columns, "
                                          "meaning, grain and classification. Call this before writing SQL."},
    "run_sql": {"input": {"sql": "one PostgreSQL SELECT on mart.<dataset>"},
                "does": "Run a read-only query on the certified datasets. Ratios are fractions (0.209 = 20.9%). "
                        "Returns columns and rows; cite the result as [T<step>]."},
    "search_documents": {"input": {"query": "what to look for", "k": "number of passages, 1-6 (default 4)"},
                         "does": "Search policy documents (directives, instructions, notes) for rules, thresholds "
                                 "and deadlines. Returns passages with ids D1, D2...; cite them as [D<n>]."},
    "glossary": {"input": {"term": "a business term, e.g. NPL ratio"},
                 "does": "The agreed definition, formula and columns of a business term."},
}


class ToolError(Exception):
    """A problem the model can fix (bad arguments, refused SQL): returned to it as the observation."""


@dataclass
class Context:
    engine: Engine
    principal: Principal
    embedder: object = None
    passages: dict[str, rag_search.Hit] = field(default_factory=dict)   # D-ids handed out in this run
    data_steps: set[int] = field(default_factory=set)                  # steps whose run_sql succeeded
    sql_steps: set[int] = field(default_factory=set)                   # every run_sql step, even refused ones

    def __post_init__(self):
        self.catalog = access.load_catalog(self.engine)


def _dump(obj) -> str:
    out = json.dumps(obj, default=str, ensure_ascii=False)
    return out if len(out) <= MAX_OBSERVATION_CHARS else out[:MAX_OBSERVATION_CHARS] + ' ... [truncated]'


def list_datasets(ctx: Context, _: dict, step: int) -> str:
    out = []
    for ds in access.visible_datasets(ctx.principal, ctx.catalog):
        cols = access.visible_columns(ctx.principal, ds)
        out.append({"dataset": f"mart.{ds.name}", "description": ds.description, "grain": ds.grain,
                    "classification": ds.classification,
                    "columns": [{"name": c.name, "type": c.data_type, "meaning": c.description,
                                 **({"glossary": c.terms} if c.terms else {})} for c in cols]})
    note = (f"You only see rows of institution {ctx.principal.institution_code}."
            if ctx.principal.row_filter else None)
    return _dump({"datasets": out, **({"note": note} if note else {})})


def run_sql(ctx: Context, args: dict, step: int) -> str:
    sql = args.get("sql")
    ctx.sql_steps.add(step)
    if not isinstance(sql, str) or not sql.strip():
        raise ToolError("run_sql needs {\"sql\": \"SELECT ...\"}")
    allowed = {}
    for ds in access.visible_datasets(ctx.principal, ctx.catalog):
        cols = {c.name for c in access.visible_columns(ctx.principal, ds)}
        rf = ctx.principal.row_filter if ctx.principal.row_filter in ds.column_names() else None
        allowed[ds.name] = sqlguard.DatasetAccess(cols, len(cols) < len(ds.columns), rf)
    try:
        safe = sqlguard.guard(sql, allowed, ctx.principal.institution_code, max_rows=MAX_ROWS_TO_MODEL)
        columns, rows, truncated = sqlguard.execute(ctx.engine, safe, max_rows=MAX_ROWS_TO_MODEL)
    except sqlguard.SQLRejected as exc:
        raise ToolError(f"SQL refused: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - database errors (bad column type, timeout) go back to the model
        msg = str(getattr(exc, "orig", exc)).splitlines()[0][:300]
        raise ToolError(f"the query failed: {msg}") from None
    ctx.data_steps.add(step)
    return _dump({"ref": f"T{step}", "columns": columns, "rows": rows, "row_count": len(rows),
                  **({"note": f"only the first {MAX_ROWS_TO_MODEL} rows are shown; aggregate or filter"}
                     if truncated else {})})


def search_documents(ctx: Context, args: dict, step: int) -> str:
    query = args.get("query")
    if not isinstance(query, str) or len(query.strip()) < 3:
        raise ToolError("search_documents needs {\"query\": \"...\"}")
    k = args.get("k", 4)
    k = min(max(int(k), 1), 6) if isinstance(k, int | float | str) and str(k).isdigit() else 4
    hits = rag_search.search(ctx.engine, query, access.document_levels(ctx.principal), k=k, embedder=ctx.embedder)
    out = []
    for h in hits:
        pid = f"D{len(ctx.passages) + 1}"
        ctx.passages[pid] = h
        out.append({"id": pid, "document": h.title, "where": h.citation, "text": h.content})
    return _dump({"passages": out} if out else {"passages": [], "note": "no passage found"})


def glossary(ctx: Context, args: dict, step: int) -> str:
    term = args.get("term")
    if not isinstance(term, str) or not term.strip():
        raise ToolError("glossary needs {\"term\": \"...\"}")
    with ctx.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT t.name, t.definition, t.formula, t.unit, t.status,
                   coalesce(array_agg(g.asset_id || '.' || g.column_name) FILTER (WHERE g.asset_id LIKE 'mart.%'),
                            '{}') AS columns
            FROM meta.glossary_term t LEFT JOIN meta.glossary_term_column g USING (term_id)
            WHERE t.name ILIKE :q OR t.term_id ILIKE :q OR array_to_string(t.synonyms, ' ') ILIKE :q
            GROUP BY t.term_id ORDER BY t.name LIMIT 5"""), {"q": f"%{term.strip()}%"}).mappings().all()
    # Only reveal where a term lives if the user may see that dataset: the API answers "not found" for
    # forbidden datasets, so the glossary must not confirm they exist either (metadata can leak too).
    visible = {f"mart.{ds.name}." for ds in access.visible_datasets(ctx.principal, ctx.catalog)}
    terms = [{**dict(r), "columns": [c for c in r["columns"] if any(c.startswith(v) for v in visible)]}
             for r in rows]
    return _dump({"terms": terms} if terms else {"terms": [], "note": f"no term matches {term!r}"})


TOOLS = {"list_datasets": list_datasets, "run_sql": run_sql, "search_documents": search_documents,
         "glossary": glossary}

"""
The data catalogue: what data exists, what it means, who owns it, how sensitive it is,
and where it comes from (lineage).

Nothing here is typed in by hand. Metadata is HARVESTED from the systems themselves:
  * dbt manifest       - models, seeds, sources, descriptions, domain/classification (config.meta),
                         and model-to-model lineage (depends_on)
  * PostgreSQL         - the columns that really exist (information_schema), so documentation
                         that drifts from reality is caught
  * ClickHouse         - tables, columns and their comments (system.tables / system.columns),
                         and materialized-view lineage from the view definitions
  * the publisher code - which warehouse table each ClickHouse table is copied from

build() returns an in-memory Catalog; write() stores it in the meta.catalog_* tables.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

import pandas as pd
import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config

log = logging.getLogger("catalog")
GOV_DIR = config.CONFIG_DIR / "governance"
MANIFEST = config.ROOT / "warehouse" / "target" / "manifest.json"
PG_SCHEMAS = ("raw", "staging", "intermediate", "mart", "reference", "meta")
GOVERNED_PG_SCHEMAS = ("raw", "mart", "reference")   # every table here must be catalogued


@dataclass
class Asset:
    asset_id: str
    platform: str                 # external | warehouse | analytics
    layer: str
    name: str
    description: str | None = None
    domain: str | None = None
    classification: str | None = None
    row_count: int | None = None
    grain: list[str] | None = None


@dataclass
class Column:
    asset_id: str
    column_name: str
    position: int | None = None
    data_type: str | None = None
    description: str | None = None
    classification: str | None = None
    classification_source: str | None = None    # column | asset
    in_database: bool = True


@dataclass
class Edge:
    source: str
    target: str
    via: str


@dataclass
class Catalog:
    assets: dict[str, Asset] = field(default_factory=dict)
    columns: list[Column] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)

    def columns_of(self, asset_id: str) -> list[Column]:
        return [c for c in self.columns if c.asset_id == asset_id]

    def column(self, ref: str) -> Column | None:
        """Look up 'asset.column', e.g. 'mart.fct_prudential_monthly.npl_ratio'."""
        asset_id, _, name = ref.rpartition(".")
        return next((c for c in self.columns if c.asset_id == asset_id and c.column_name == name), None)

    def upstream(self, asset_id: str) -> set[str]:
        return _walk(asset_id, _index(self.edges, "target", "source"))

    def downstream(self, asset_id: str) -> set[str]:
        return _walk(asset_id, _index(self.edges, "source", "target"))


def _index(edges: list[Edge], key: str, value: str) -> dict[str, list[str]]:
    idx: dict[str, list[str]] = {}
    for e in edges:
        idx.setdefault(getattr(e, key), []).append(getattr(e, value))
    return idx


def _walk(start: str, idx: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    todo = [start]
    while todo:
        for nxt in idx.get(todo.pop(), []):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


# --- configuration -------------------------------------------------------------------------------
def load_config() -> dict:
    return {name: yaml.safe_load((GOV_DIR / f"{name}.yml").read_text(encoding="utf-8"))
            for name in ("domains", "classification", "glossary")}


# --- harvesting ----------------------------------------------------------------------------------
def _meta(node: dict) -> dict:
    return {**(node.get("meta") or {}), **((node.get("config") or {}).get("meta") or {})}


def from_manifest(manifest: dict) -> tuple[Catalog, dict[str, dict[str, dict]]]:
    """Assets and lineage from the dbt manifest, plus the columns each asset DECLARES."""
    cat = Catalog()
    declared: dict[str, dict[str, dict]] = {}
    ids: dict[str, str] = {}                     # dbt unique_id -> asset_id

    for uid, src in manifest["sources"].items():
        asset_id = f"{src['schema']}.{src['name']}"
        ids[uid] = asset_id
        meta = _meta(src)
        cat.assets[asset_id] = Asset(asset_id, "warehouse", src["schema"], src["name"], src.get("description") or None,
                                     meta.get("domain"), meta.get("classification"))
        declared[asset_id] = src.get("columns", {})
        if origin := meta.get("origin"):
            system = origin.split(".")[0]
            cat.assets.setdefault(origin, Asset(origin, "external", "source", origin,
                                                f"Table in the {system} source system", meta.get("domain"),
                                                meta.get("classification")))
            cat.edges.append(Edge(origin, asset_id, "extract"))

    for uid, node in manifest["nodes"].items():
        if node["resource_type"] not in ("model", "seed"):
            continue
        asset_id = f"{node['schema']}.{node['name']}"
        ids[uid] = asset_id
        meta = _meta(node)
        cat.assets[asset_id] = Asset(asset_id, "warehouse", node["schema"], node["name"],
                                     node.get("description") or None, meta.get("domain"), meta.get("classification"),
                                     grain=meta.get("grain"))
        declared[asset_id] = node.get("columns", {})
        if node["resource_type"] == "seed" and (origin := meta.get("origin")):
            cat.assets.setdefault(origin, Asset(origin, "external", "source", origin,
                                                "Reference data maintained in the repository", "data_management",
                                                "public"))
            cat.edges.append(Edge(origin, asset_id, "extract"))

    for uid, node in manifest["nodes"].items():
        if node["resource_type"] == "model":
            for parent in node["depends_on"]["nodes"]:
                if parent in ids:
                    cat.edges.append(Edge(ids[parent], ids[uid], "dbt"))
    return cat, declared


def _merge_columns(cat: Catalog, asset_id: str, actual: list[tuple[str, int, str, str | None]],
                   declared: dict[str, dict], comment_classified: dict[str, str] | None = None) -> None:
    """Combine the columns that EXIST with the metadata that is DECLARED for them."""
    asset = cat.assets[asset_id]
    seen = set()
    for name, position, dtype, comment in actual:
        seen.add(name)
        decl = declared.get(name, {})
        own = _meta(decl).get("classification") or (comment_classified or {}).get(name)
        cat.columns.append(Column(asset_id, name, position, dtype, decl.get("description") or comment or None,
                                  own or asset.classification, "column" if own else "asset", True))
    for name, decl in declared.items():
        if name not in seen:      # documented, but not in the database: stale metadata
            cat.columns.append(Column(asset_id, name, None, None, decl.get("description") or None,
                                      _meta(decl).get("classification") or asset.classification,
                                      "column" if _meta(decl).get("classification") else "asset", False))


def add_postgres(cat: Catalog, declared: dict, wh: Engine) -> None:
    with wh.begin() as conn:
        # dbt rebuilds tables on every run, and a new table has no statistics (reltuples = -1).
        # Refresh them first, so row counts are real, not "unknown shown as 0".
        for (name,) in conn.execute(text("""SELECT format('%I.%I', schemaname, tablename) FROM pg_tables
                                            WHERE schemaname = ANY(:s)"""), {"s": list(GOVERNED_PG_SCHEMAS)}):
            conn.execute(text(f"ANALYZE {name}"))
    with wh.connect() as conn:
        cols = pd.read_sql(text("""
            SELECT table_schema || '.' || table_name AS asset_id, column_name, ordinal_position, data_type
            FROM information_schema.columns WHERE table_schema = ANY(:schemas)
            ORDER BY 1, 3"""), conn, params={"schemas": list(PG_SCHEMAS)})
        tables = pd.read_sql(text("""
            SELECT n.nspname || '.' || c.relname AS asset_id, n.nspname AS schema, c.relname AS name,
                   CASE WHEN c.relkind IN ('r', 'p') AND c.reltuples >= 0 THEN c.reltuples::bigint END AS row_count
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(:schemas) AND c.relkind IN ('r', 'p', 'v', 'm')"""),
            conn, params={"schemas": list(GOVERNED_PG_SCHEMAS)})
    for t in tables.itertuples():
        if t.asset_id not in cat.assets:       # a table nobody declared: catalogued with NO metadata
            cat.assets[t.asset_id] = Asset(t.asset_id, "warehouse", t.schema, t.name)
            declared.setdefault(t.asset_id, {})
        cat.assets[t.asset_id].row_count = None if pd.isna(t.row_count) else int(t.row_count)
    by_asset = {a: list(g[["column_name", "ordinal_position", "data_type"]].itertuples(index=False))
                for a, g in cols.groupby("asset_id")}
    for asset_id, asset in cat.assets.items():
        if asset.platform == "warehouse":
            actual = [(n, int(p), d, None) for n, p, d in by_asset.get(asset_id, [])]
            _merge_columns(cat, asset_id, actual, declared.get(asset_id, {}))


def _parse_comment(comment: str, levels: set[str], with_domain: bool) -> tuple[str | None, str | None, str | None]:
    """'confidential | domain | text' -> (classification, domain, description)."""
    parts = [p.strip() for p in (comment or "").split("|")]
    if len(parts) > 1 and parts[0] in levels:
        if with_domain and len(parts) > 2:
            return parts[0], parts[1], " | ".join(parts[2:])
        return parts[0], None, " | ".join(parts[1:])
    return None, None, (comment or None)


def add_clickhouse(cat: Catalog, ch, levels: set[str]) -> None:
    from imari.olap import publish
    db = publish.DB
    tables = ch.query_df(f"SELECT name, engine, comment, create_table_query, total_rows FROM system.tables "
                         f"WHERE database = '{db}' AND NOT endsWith(name, '__new') ORDER BY name")
    cols = ch.query_df(f"SELECT table, name, position, type, comment FROM system.columns "
                       f"WHERE database = '{db}' AND NOT endsWith(table, '__new') ORDER BY table, position")
    for t in tables.itertuples():
        if t.engine == "MaterializedView":    # not data of its own: a lineage edge
            to = re.search(r"\bTO\s+`?\w+`?\.`?(\w+)", t.create_table_query)
            frm = re.search(r"\bFROM\s+`?\w+`?\.`?(\w+)", t.create_table_query)
            if to and frm:
                cat.edges.append(Edge(f"clickhouse.{frm.group(1)}", f"clickhouse.{to.group(1)}",
                                      f"materialized_view:{t.name}"))
            continue
        level, domain, desc = _parse_comment(t.comment, levels, with_domain=True)
        asset_id = f"clickhouse.{t.name}"
        rows = None if pd.isna(t.total_rows) else int(t.total_rows)
        cat.assets[asset_id] = Asset(asset_id, "analytics", "analytics", t.name, desc, domain, level, rows)
        tcols = cols[cols["table"] == t.name]
        overrides, actual = {}, []
        for c in tcols.itertuples():
            lvl, _, cdesc = _parse_comment(c.comment, levels, with_domain=False)
            if lvl:
                overrides[c.name] = lvl
            actual.append((c.name, int(c.position), c.type, cdesc))
        _merge_columns(cat, asset_id, actual, {}, overrides)
    for target, select in publish.PUBLISHED_FROM.items():
        if f"clickhouse.{target}" in cat.assets:
            for schema, table in re.findall(r"\bFROM\s+(\w+)\.(\w+)", select):
                cat.edges.append(Edge(f"{schema}.{table}", f"clickhouse.{target}", "publish"))


def build(wh: Engine, ch=None, manifest_path=MANIFEST) -> Catalog:
    """Harvest the full catalogue. Run `dbt parse` first so the manifest is current."""
    conf = load_config()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cat, declared = from_manifest(manifest)
    add_postgres(cat, declared, wh)
    if ch is not None:
        add_clickhouse(cat, ch, set(conf["classification"]["levels"]))
    log.info("catalogue: %d assets, %d columns, %d lineage edges", len(cat.assets), len(cat.columns), len(cat.edges))
    return cat


# --- storing -------------------------------------------------------------------------------------
def write(wh: Engine, cat: Catalog) -> None:
    """Replace the stored catalogue in ONE transaction: readers see the old or the new, never half."""
    conf = load_config()
    terms = conf["glossary"]["terms"]
    with wh.begin() as conn:
        for table in ("glossary_term_column", "glossary_term", "lineage_edge", "catalog_column", "catalog_asset",
                      "data_domain"):
            conn.execute(text(f"DELETE FROM meta.{table}"))
        conn.execute(text("INSERT INTO meta.data_domain VALUES (:d, :description, :owner, :steward)"),
                     [{"d": d, **v} for d, v in conf["domains"]["domains"].items()])
        conn.execute(text("""INSERT INTO meta.catalog_asset (asset_id, platform, layer, name, description, domain,
                                                            classification, row_count, grain)
                             VALUES (:asset_id, :platform, :layer, :name, :description, :domain, :classification,
                                     :row_count, :grain)"""), [vars(a) for a in cat.assets.values()])
        conn.execute(text("""INSERT INTO meta.catalog_column VALUES (:asset_id, :column_name, :position, :data_type,
                             :description, :classification, :classification_source, :in_database)"""),
                     [vars(c) for c in cat.columns])
        edges = {(e.source, e.target): e for e in cat.edges}
        conn.execute(text("INSERT INTO meta.lineage_edge VALUES (:source, :target, :via)"),
                     [vars(e) for e in edges.values()])
        conn.execute(text("""INSERT INTO meta.glossary_term VALUES (:id, :name, :domain, :status, :definition,
                             :formula, :unit, :synonyms, :dq_rules)"""),
                     [{"formula": None, "unit": None, "synonyms": [], **t} for t in terms])
        links = [{"t": t["id"], "a": ref.rpartition(".")[0], "c": ref.rpartition(".")[2]}
                 for t in terms for ref in t["implemented_by"]]
        conn.execute(text("INSERT INTO meta.glossary_term_column VALUES (:t, :a, :c)"), links)
    log.info("catalogue stored in meta.catalog_* (%d glossary terms)", len(terms))


# --- impact analysis and provenance (recursive SQL over the stored lineage) ----------------------
_WALK = """
WITH RECURSIVE walk AS (
    SELECT {next} AS asset_id, 1 AS depth, ARRAY[{this}, {next}] AS path
    FROM meta.lineage_edge WHERE {this} = :asset
    UNION ALL
    SELECT e.{next}, w.depth + 1, w.path || e.{next}
    FROM meta.lineage_edge e JOIN walk w ON e.{this} = w.asset_id
    WHERE NOT e.{next} = ANY(w.path)                       -- guard against cycles
)
SELECT w.asset_id, min(w.depth) AS depth, a.layer, a.classification, d.owner, d.steward
FROM walk w
LEFT JOIN meta.catalog_asset a USING (asset_id)
LEFT JOIN meta.data_domain d ON d.domain = a.domain
GROUP BY w.asset_id, a.layer, a.classification, d.owner, d.steward
ORDER BY depth, w.asset_id
"""


def impact(wh: Engine, asset_id: str) -> pd.DataFrame:
    """Everything DOWNSTREAM of an asset: what breaks if it changes, and whom to tell."""
    with wh.connect() as conn:
        return pd.read_sql(text(_WALK.format(this="source", next="target")), conn, params={"asset": asset_id})


def provenance(wh: Engine, asset_id: str) -> pd.DataFrame:
    """Everything UPSTREAM of an asset: where its data comes from (root-cause analysis)."""
    with wh.connect() as conn:
        return pd.read_sql(text(_WALK.format(this="target", next="source")), conn, params={"asset": asset_id})

"""
Authorization: what a caller may see, decided by the DATA CATALOGUE, not by code.

Each role has a clearance (config/governance/access.yml). Each dataset and column has a
classification (harvested into meta.catalog_* in Phase 4). Then:
  * dataset level  - visible if clearance >= the dataset's classification       (OWASP API1/API5)
  * column level   - columns above the clearance are removed, and cannot even be
                     used as filters (a filter on a hidden column leaks its values)  (OWASP API3)
  * row level      - 'institution' users see only rows of their own institution
A new mart, or a reclassified column, changes what the API serves without changing its code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config

GOV_DIR = config.CONFIG_DIR / "governance"


@lru_cache(maxsize=1)
def policy() -> dict:
    return yaml.safe_load((GOV_DIR / "access.yml").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def levels() -> list[str]:
    """Classification levels, least to most sensitive."""
    return list(yaml.safe_load((GOV_DIR / "classification.yml").read_text(encoding="utf-8"))["levels"])


def rank(level: str | None) -> int:
    """Unknown or missing classification ranks as MORE sensitive than anything: fail closed."""
    return levels().index(level) if level in levels() else len(levels())


@dataclass(frozen=True)
class Principal:
    name: str                       # user:alice or key:research-agent
    role: str
    institution_code: str | None = None

    @property
    def rules(self) -> dict:
        return policy()["roles"][self.role]

    @property
    def clearance(self) -> str:
        return self.rules["clearance"]

    @property
    def row_filter(self) -> str | None:
        return self.rules.get("row_filter")

    @property
    def unfiltered_max(self) -> str:
        return self.rules.get("unfiltered_max", "public")

    @property
    def can_read_audit(self) -> bool:
        return bool(self.rules.get("can_read_audit"))

    def cleared_for(self, level: str | None) -> bool:
        return rank(level) <= rank(self.clearance)


@dataclass
class ColumnInfo:
    name: str
    data_type: str | None
    classification: str | None
    description: str | None
    terms: list[str] = field(default_factory=list)


@dataclass
class Dataset:
    name: str
    asset_id: str
    description: str | None
    classification: str | None
    domain: str | None
    owner: str | None
    steward: str | None
    grain: list[str]
    row_count: int | None
    columns: list[ColumnInfo]

    def column_names(self) -> set[str]:
        return {c.name for c in self.columns}


def load_catalog(engine: Engine) -> dict[str, Dataset]:
    """Every dataset the API may serve (certified layers only), with its columns, from the catalogue."""
    layers = policy()["served_layers"]
    with engine.connect() as conn:
        assets = conn.execute(text("""
            SELECT a.asset_id, a.name, a.description, a.classification, a.domain, d.owner, d.steward,
                   coalesce(a.grain, '{}') AS grain, a.row_count
            FROM meta.catalog_asset a LEFT JOIN meta.data_domain d USING (domain)
            WHERE a.layer = ANY(:layers) ORDER BY a.name"""), {"layers": layers}).mappings().all()
        cols = conn.execute(text("""
            SELECT c.asset_id, c.column_name, c.data_type, c.classification, c.description,
                   coalesce(array_agg(t.name ORDER BY t.name) FILTER (WHERE t.name IS NOT NULL), '{}') AS terms
            FROM meta.catalog_column c
            JOIN meta.catalog_asset a USING (asset_id)
            LEFT JOIN meta.glossary_term_column g USING (asset_id, column_name)
            LEFT JOIN meta.glossary_term t USING (term_id)
            WHERE a.layer = ANY(:layers) AND c.in_database
            GROUP BY c.asset_id, c.column_name, c.data_type, c.classification, c.description, c.position
            ORDER BY c.asset_id, c.position"""), {"layers": layers}).mappings().all()
    out = {}
    for a in assets:
        columns = [ColumnInfo(c["column_name"], c["data_type"], c["classification"], c["description"],
                              list(c["terms"])) for c in cols if c["asset_id"] == a["asset_id"]]
        out[a["name"]] = Dataset(a["name"], a["asset_id"], a["description"], a["classification"], a["domain"],
                                 a["owner"], a["steward"], list(a["grain"]), a["row_count"], columns)
    return out


def can_see(p: Principal, ds: Dataset) -> bool:
    if not p.cleared_for(ds.classification):
        return False
    if p.row_filter and p.row_filter not in ds.column_names():
        # The row filter can't be applied: only what the role may see unfiltered (fail closed).
        return rank(ds.classification) <= rank(p.unfiltered_max)
    return True


def document_levels(p: Principal) -> list[str]:
    """Classifications of documents this caller may retrieve. Documents can't be row-filtered,
    so row-filtered roles get only what they may see unfiltered."""
    top = p.unfiltered_max if p.row_filter else p.clearance
    return levels()[: rank(top) + 1]


def visible_columns(p: Principal, ds: Dataset) -> list[ColumnInfo]:
    return [c for c in ds.columns if p.cleared_for(c.classification)]


def visible_datasets(p: Principal, catalog: dict[str, Dataset]) -> list[Dataset]:
    return [ds for ds in catalog.values() if can_see(p, ds)]

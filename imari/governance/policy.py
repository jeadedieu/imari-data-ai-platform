"""
Governance policy as code: the rules of docs/governance/policy.md, checked automatically on
every pipeline run. A failed check fails the run, the same way a failed test fails a build.

  GOV-01 Ownership        every asset belongs to a known domain (so it has an owner and a steward)
  GOV-02 Documentation    governed assets and every mart column are described; marts declare their grain
  GOV-03 Classification   every column of every governed asset has a valid classification
  GOV-04 Metadata drift   documented columns really exist in the database
  GOV-05 Glossary         approved terms point at real columns and real data quality rules
  GOV-06 Handling         no column sits on a platform its classification forbids
  GOV-07 Pseudonymisation no raw payer id reached the analytics platform (checks the DATA itself)
  GOV-08 Lineage          every published asset traces back to a source system
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.governance.catalog import Catalog

log = logging.getLogger("governance")
GOVERNED_LAYERS = {"raw", "mart", "reference", "analytics"}
PUBLISHED_LAYERS = {"mart", "analytics"}
GENERATED_IN_PLACE = {"clickhouse.dim_date", "clickhouse.publish_log"}   # created by the platform itself


@dataclass
class CheckResult:
    check_id: str
    name: str
    status: str = "passed"                       # passed | failed | skipped
    findings: list[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.status = "failed"
        self.findings.append(message)


def _rule_ids() -> set[str]:
    rules = yaml.safe_load((config.CONFIG_DIR / "dq_rules.yml").read_text(encoding="utf-8"))["rules"]
    return {r["id"] for r in rules}


def check_catalog(cat: Catalog, conf: dict) -> list[CheckResult]:
    domains = set(conf["domains"]["domains"])
    levels = conf["classification"]["levels"]
    governed = [a for a in cat.assets.values() if a.layer in GOVERNED_LAYERS]

    gov01 = CheckResult("GOV-01", "Every asset has an accountable domain")
    for a in cat.assets.values():
        if a.domain not in domains:
            gov01.fail(f"{a.asset_id}: domain {a.domain!r} is not a known domain")

    gov02 = CheckResult("GOV-02", "Governed assets and mart columns are documented")
    for a in governed:
        if not a.description:
            gov02.fail(f"{a.asset_id}: no description")
        if a.layer == "mart":
            existing = {c.column_name for c in cat.columns_of(a.asset_id) if c.in_database}
            if not a.grain:
                gov02.fail(f"{a.asset_id}: no grain declared (the columns that identify one row)")
            elif not set(a.grain) <= existing:
                gov02.fail(f"{a.asset_id}: grain {a.grain} names columns that do not exist")
            for c in cat.columns_of(a.asset_id):
                if c.in_database and not c.description:
                    gov02.fail(f"{a.asset_id}.{c.column_name}: no description")

    gov03 = CheckResult("GOV-03", "Every governed column has a valid classification")
    for a in governed:
        if a.classification not in levels:
            gov03.fail(f"{a.asset_id}: classification {a.classification!r} is not a valid level")
        for c in cat.columns_of(a.asset_id):
            if c.classification not in levels:
                gov03.fail(f"{a.asset_id}.{c.column_name}: classification {c.classification!r} is not valid")

    gov04 = CheckResult("GOV-04", "Documented columns exist in the database")
    for c in cat.columns:
        if not c.in_database:
            gov04.fail(f"{c.asset_id}.{c.column_name}: documented but not in the database")

    gov05 = CheckResult("GOV-05", "Glossary terms link to real columns and real quality rules")
    rule_ids = _rule_ids()
    analytics_harvested = any(a.platform == "analytics" for a in cat.assets.values())
    for t in conf["glossary"]["terms"]:
        if t["domain"] not in domains:
            gov05.fail(f"term {t['id']}: unknown domain {t['domain']!r}")
        for rule in t.get("dq_rules", []):
            if rule not in rule_ids:
                gov05.fail(f"term {t['id']}: data quality rule {rule} does not exist")
        if t["status"] == "approved":
            if not t["implemented_by"]:
                gov05.fail(f"term {t['id']}: approved but implemented by no column")
            for ref in t["implemented_by"]:
                if ref.startswith("clickhouse.") and not analytics_harvested:
                    continue                  # ClickHouse not reachable in this run (e.g. CI)
                col = cat.column(ref)
                if col is None or not col.in_database:
                    gov05.fail(f"term {t['id']}: column {ref} is not in the catalogue")

    gov06 = CheckResult("GOV-06", "No column is stored on a platform its classification forbids")
    for c in cat.columns:
        platform = cat.assets[c.asset_id].platform
        allowed = levels.get(c.classification, {}).get("allowed_platforms", [])
        if c.in_database and platform != "external" and c.classification in levels and platform not in allowed:
            gov06.fail(f"{c.asset_id}.{c.column_name}: {c.classification} data is not allowed on the "
                       f"{platform} platform")

    gov08 = CheckResult("GOV-08", "Every published asset traces back to a source system")
    for a in cat.assets.values():
        if a.layer in PUBLISHED_LAYERS and a.asset_id not in GENERATED_IN_PLACE:
            if not any(cat.assets[u].platform == "external" for u in cat.upstream(a.asset_id) if u in cat.assets):
                gov08.fail(f"{a.asset_id}: no lineage back to a source system")

    return [gov01, gov02, gov03, gov04, gov05, gov06, gov08]


def check_pseudonymisation(wh: Engine, ch) -> CheckResult:
    """A control on the DATA, not the metadata: a comment saying 'pseudonymised' proves nothing.
    Real payer ids are 1..max(payer_id); a 60-bit pseudonym falls in that range with odds of
    about 1 in 2 trillion. Any value in range means raw ids leaked."""
    result = CheckResult("GOV-07", "No raw payer id reached the analytics platform")
    if ch is None:
        result.status = "skipped"
        result.findings.append("ClickHouse not available")
        return result
    from imari.olap import publish
    with wh.connect() as conn:
        max_raw = conn.execute(text("SELECT max(payer_id) FROM raw.payment_transaction")).scalar()
    if max_raw is None:
        return result
    leaked = int(ch.query_df(f"SELECT count() AS n FROM {publish.DB}.fact_payment "
                             f"WHERE payer_id <= {int(max_raw)}")["n"].iloc[0])
    if leaked:
        result.fail(f"clickhouse.fact_payment: {leaked} rows hold a raw payer id - "
                    f"run: python -m imari.pipeline --step publish --full")
    return result


def run(cat: Catalog, conf: dict, wh: Engine, ch=None) -> list[CheckResult]:
    results = check_catalog(cat, conf)
    results.insert(6, check_pseudonymisation(wh, ch))
    with wh.begin() as conn:
        conn.execute(text("INSERT INTO meta.governance_result (check_id, check_name, status, findings) "
                          "VALUES (:check_id, :name, :status, CAST(:findings AS jsonb))"),
                     [{**vars(r), "findings": json.dumps(r.findings)} for r in results])
    for r in results:
        log.log(logging.INFO if r.status != "failed" else logging.ERROR, "%s %-8s %s%s", r.check_id, r.status,
                r.name, f" ({len(r.findings)} findings)" if r.status == "failed" else "")
        for f in r.findings[:10] if r.status == "failed" else []:
            log.error("    %s", f)
    return results

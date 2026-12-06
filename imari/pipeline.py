"""
Run the Imari ingestion pipeline.

  python -m imari.pipeline                 all steps
  python -m imari.pipeline --step returns  only the returns system
  python -m imari.pipeline --step worldbank
  python -m imari.pipeline --step transform   dbt build (models + technical tests)
  python -m imari.pipeline --step quality     run the data quality rules + write the scorecard
  python -m imari.pipeline --step profile     profile the main tables
  python -m imari.pipeline --step marts       build the certified marts (after quality)
  python -m imari.pipeline --step publish     publish marts + payments to ClickHouse (reconciled)
  python -m imari.pipeline --step benchmark   PostgreSQL vs ClickHouse benchmark
  python -m imari.pipeline --step governance  harvest the data catalogue + run the governance policy checks
  python -m imari.pipeline --step rag         index the policy documents (corpus/manifest.yml)

"all" = returns -> worldbank -> transform -> quality -> marts -> publish.
Each step is idempotent: running it twice gives the same result as running it once.
"""
from __future__ import annotations

import argparse
import logging

from imari import config, db, transform
from imari.api import admin as api_admin
from imari.governance import __main__ as governance
from imari.olap import benchmark, ch, publish
from imari.quality import engine as dq_engine
from imari.quality import profile as dq_profile
from imari.quality import report as dq_report
from imari.sources import returns_oltp, worldbank

log = logging.getLogger("pipeline")


def setup(wh) -> None:
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "001_raw.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "002_quality.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "003_payments.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "004_governance.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "005_security.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "006_rag.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "007_agent.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "008_eval.sql")
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "009_ops.sql")
    api_admin.ensure_api_role(wh)      # the data API's least-privilege database role


def run_worldbank(wh) -> None:
    defs, obs = worldbank.extract()
    db.upsert(wh, defs, "raw.wb_indicator", ["indicator_id"], "worldbank.indicator",
              newer_when="(raw.wb_indicator.name, raw.wb_indicator.source_note) IS DISTINCT FROM "
                         "(EXCLUDED.name, EXCLUDED.source_note)")
    # The World Bank revises past values; re-reading every year and upserting
    # only changed values captures those revisions without duplicating anything.
    db.upsert(wh, obs, "raw.wb_observation", ["indicator_id", "country_iso3", "year"], "worldbank.observation",
              newer_when="(raw.wb_observation.value, raw.wb_observation.obs_status) IS DISTINCT FROM "
                         "(EXCLUDED.value, EXCLUDED.obs_status)")


def run_returns(wh) -> None:
    returns_oltp.extract_and_load(db.oltp_engine(), wh)


def main() -> None:
    parser = argparse.ArgumentParser(description="Imari ingestion pipeline")
    parser.add_argument("--step", default="all", choices=["all", "worldbank", "returns", "transform", "quality",
                                                          "profile", "marts", "publish", "benchmark", "governance",
                                                          "rag"])
    parser.add_argument("--full", action="store_true", help="publish: republish every month, not only changed ones")
    args = parser.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()
    setup(wh)
    if args.step in ("all", "returns"):
        run_returns(wh)
    if args.step in ("all", "worldbank"):
        run_worldbank(wh)
    # Marts are built AFTER the quality rules, because they publish only returns that passed.
    if args.step in ("all", "transform") and not transform.run_dbt(["build", "--exclude", "marts"]):
        raise SystemExit("dbt build failed - fix it before running the quality rules")
    if args.step in ("all", "quality"):
        dq_engine.run(wh)
        dq_report.build(wh)
    if args.step == "profile":
        dq_profile.run(wh)
    if args.step in ("all", "marts") and not transform.run_dbt(["build", "--select", "marts"]):
        raise SystemExit("building the marts failed")
    if args.step in ("all", "publish"):
        publish.publish_all(ch.connect(), wh, full=args.full)
    if args.step == "benchmark":
        benchmark.run(ch.connect(), wh)
    if args.step in ("all", "rag"):
        from imari.rag import ingest as rag_ingest
        rag_ingest.ingest(wh)
    # Governance last: it catalogues what the run produced and fails the run if policy is violated.
    if args.step in ("all", "governance") and not governance.build(wh, governance._clickhouse()):
        raise SystemExit("governance policy checks failed - see docs/governance/catalog.md")
    log.info("pipeline finished (%s)", args.step)


if __name__ == "__main__":
    main()

"""
Data governance commands:

  python -m imari.governance build                 harvest the catalogue, run the policy checks,
                                                   write docs/governance/*.md (fails if a check fails)
  python -m imari.governance impact <asset>        what is downstream of <asset>, and whom to notify
  python -m imari.governance provenance <asset>    where the data in <asset> comes from

Assets are named like: raw.returns_submission_line, mart.fct_prudential_monthly, clickhouse.fact_payment
"""
from __future__ import annotations

import argparse
import logging

from imari import config, db, transform
from imari.governance import catalog, docs, policy

log = logging.getLogger("governance")


def _clickhouse():
    """ClickHouse is optional here: without it the catalogue covers PostgreSQL only."""
    if not config.CLICKHOUSE_HOST:
        return None
    from imari.olap import ch
    try:
        client = ch.connect()
        client.query_df("SELECT 1 AS ok")
        return client
    except Exception as exc:  # noqa: BLE001 - any connection problem means "not available"
        log.warning("ClickHouse not reachable (%s): cataloguing PostgreSQL only", type(exc).__name__)
        return None


def build(wh, ch=None) -> bool:
    if not transform.run_dbt(["parse", "--quiet"]):
        raise SystemExit("dbt parse failed")
    conf = catalog.load_config()
    cat = catalog.build(wh, ch)
    catalog.write(wh, cat)
    results = policy.run(cat, conf, wh, ch)
    docs.render(cat, conf, results)
    failed = [r.check_id for r in results if r.status == "failed"]
    if failed:
        log.error("governance policy violated: %s (see docs/governance/catalog.md)", ", ".join(failed))
    else:
        log.info("governance: all policy checks passed; docs written to docs/governance/")
    return not failed


def main() -> None:
    parser = argparse.ArgumentParser(description="Imari data governance")
    parser.add_argument("command", choices=["build", "impact", "provenance"])
    parser.add_argument("asset", nargs="?")
    args = parser.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()
    if args.command == "build":
        raise SystemExit(0 if build(wh, _clickhouse()) else 1)
    if not args.asset:
        parser.error(f"{args.command} needs an asset, e.g. raw.returns_submission_line")
    df = catalog.impact(wh, args.asset) if args.command == "impact" else catalog.provenance(wh, args.asset)
    if df.empty:
        print(f"nothing {'downstream' if args.command == 'impact' else 'upstream'} of {args.asset} "
              f"(is the name right? run 'build' first)")
        return
    title = "Downstream of" if args.command == "impact" else "Upstream of"
    print(f"{title} {args.asset}:\n")
    print(df.fillna("").to_string(index=False))
    if args.command == "impact":
        owners = sorted(set(df["owner"].dropna()))
        print(f"\nOwners to notify before changing it: {', '.join(owners)}")


if __name__ == "__main__":
    main()

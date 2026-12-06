"""
Data governance tests.
  * Configuration: domains, classification levels and the glossary are consistent.
  * Lineage from the real dbt manifest.
  * Testing the tests: every policy check is fed a deliberate violation and must catch it.
  * Integration (needs the *_test databases and ClickHouse): the full catalogue build passes
    every check, impact analysis in SQL matches the catalogue, and leaked ids are caught.
"""
import copy
import json

import pytest
from sqlalchemy import text

from imari import config, db, transform
from imari.governance import catalog, policy
from imari.governance.catalog import Asset, Catalog, Column, Edge

CONF = catalog.load_config()


@pytest.fixture(scope="module")
def manifest():
    assert transform.run_dbt(["parse", "--quiet"])
    return json.loads(catalog.MANIFEST.read_text(encoding="utf-8"))


# --- configuration --------------------------------------------------------------------------------
def test_every_domain_has_an_owner_and_a_steward():
    for name, d in CONF["domains"]["domains"].items():
        assert d["owner"] and d["steward"] and d["owner"] != d["steward"], name


def test_classification_levels_and_handling_rules():
    levels = CONF["classification"]["levels"]
    assert list(levels) == ["public", "internal", "confidential", "restricted"]
    assert levels["restricted"]["allowed_platforms"] == ["warehouse"]      # never on the analytics platform


def test_glossary_terms_are_unique_and_complete():
    terms = CONF["glossary"]["terms"]
    assert len({t["id"] for t in terms}) == len(terms)
    for t in terms:
        assert t["status"] in ("approved", "draft") and t["definition"].strip()
        assert all(ref.count(".") == 2 for ref in t["implemented_by"]), t["id"]   # asset.column


# --- lineage from the dbt manifest ---------------------------------------------------------------
def test_manifest_lineage_reaches_back_to_the_source_systems(manifest):
    cat, _ = catalog.from_manifest(manifest)
    up = cat.upstream("mart.fct_prudential_monthly")
    assert {"returns_db.submission_line", "raw.returns_submission_line", "staging.stg_submission_line",
            "intermediate.int_returns_wide"} <= up
    assert "meta.dq_failure" in up            # quality results decide what gets certified
    assert "raw.wb_observation" not in up     # and nothing unrelated


def test_metadata_is_harvested_from_dbt(manifest):
    cat, declared = catalog.from_manifest(manifest)
    assert cat.assets["mart.fct_prudential_monthly"].classification == "confidential"
    assert cat.assets["raw.payment_transaction"].domain == "payments_oversight"
    assert catalog._meta(declared["raw.payment_transaction"]["payer_id"])["classification"] == "restricted"


# --- testing the tests: each check must catch a planted violation --------------------------------
def tiny_catalog() -> Catalog:
    """A small, fully compliant catalogue; each test below breaks one thing."""
    cat = Catalog()
    cat.assets = {
        "sys.t": Asset("sys.t", "external", "source", "sys.t", "source", "payments_oversight", "confidential"),
        "raw.t": Asset("raw.t", "warehouse", "raw", "t", "raw t", "payments_oversight", "confidential"),
        "mart.m": Asset("mart.m", "warehouse", "mart", "m", "mart m", "payments_oversight", "internal", grain=["n"]),
        "clickhouse.m": Asset("clickhouse.m", "analytics", "analytics", "m", "copy", "payments_oversight",
                              "internal"),
    }
    cat.columns = [Column("raw.t", "person", 1, "int", "who", "restricted", "column"),
                   Column("mart.m", "n", 1, "int", "count", "internal", "asset"),
                   Column("clickhouse.m", "n", 1, "UInt64", None, "internal", "asset")]
    cat.edges = [Edge("sys.t", "raw.t", "extract"), Edge("raw.t", "mart.m", "dbt"),
                 Edge("mart.m", "clickhouse.m", "publish")]
    return cat


def conf_without_glossary() -> dict:
    conf = copy.deepcopy(CONF)
    conf["glossary"]["terms"] = []
    return conf


def failed(cat, conf=None) -> dict[str, list[str]]:
    return {r.check_id: r.findings for r in policy.check_catalog(cat, conf or conf_without_glossary())
            if r.status == "failed"}


def test_the_compliant_catalogue_passes():
    assert failed(tiny_catalog()) == {}


def test_gov01_asset_without_an_owner():
    cat = tiny_catalog()
    cat.assets["mart.m"].domain = None
    assert "GOV-01" in failed(cat)


def test_gov02_undocumented_mart_column():
    cat = tiny_catalog()
    cat.columns[1].description = None
    assert failed(cat)["GOV-02"] == ["mart.m.n: no description"]


def test_gov02_mart_without_a_grain():
    cat = tiny_catalog()
    cat.assets["mart.m"].grain = None
    assert failed(cat)["GOV-02"] == ["mart.m: no grain declared (the columns that identify one row)"]


def test_gov03_unclassified_column():
    cat = tiny_catalog()
    cat.columns[2].classification = "secret-ish"
    assert "GOV-03" in failed(cat)


def test_gov04_documented_column_missing_from_the_database():
    cat = tiny_catalog()
    cat.columns.append(Column("mart.m", "renamed_away", None, None, "gone", "internal", "asset", in_database=False))
    assert "GOV-04" in failed(cat)


def test_gov05_glossary_pointing_at_a_column_that_does_not_exist():
    conf = conf_without_glossary()
    conf["glossary"]["terms"] = [{"id": "x", "name": "X", "domain": "payments_oversight", "status": "approved",
                                  "definition": "d", "implemented_by": ["mart.m.nope"], "dq_rules": ["RET-999"]}]
    findings = failed(tiny_catalog(), conf)["GOV-05"]
    assert any("mart.m.nope" in f for f in findings) and any("RET-999" in f for f in findings)


def test_gov06_restricted_data_on_the_analytics_platform():
    cat = tiny_catalog()
    cat.columns.append(Column("clickhouse.m", "person", 2, "UInt32", "leaked", "restricted", "column"))
    assert failed(cat)["GOV-06"] == ["clickhouse.m.person: restricted data is not allowed on the analytics platform"]


def test_gov08_published_asset_without_lineage():
    cat = tiny_catalog()
    cat.edges = [e for e in cat.edges if e.target != "raw.t"]
    assert set(failed(cat)["GOV-08"]) == {"mart.m: no lineage back to a source system",
                                          "clickhouse.m: no lineage back to a source system"}


# --- integration ----------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def built(clickhouse):
    if not config.WAREHOUSE_DB_NAME.endswith("_test"):
        pytest.skip("integration tests only run against a *_test warehouse")
    from datetime import date

    from imari import pipeline
    from imari.olap import publish
    from simulator import payments as sim
    from tests.conftest import fresh_clickhouse

    ch = fresh_clickhouse(clickhouse)
    wh = db.warehouse_engine()
    pipeline.setup(wh)
    with wh.begin() as c:
        c.execute(text("TRUNCATE raw.payment_transaction"))
    sim.write_month(wh, sim.generate_month(0, date(2022, 1, 1), 2000), date(2022, 1, 1))
    assert transform.run_dbt(["seed", "--quiet"]) and transform.run_dbt(["run", "--quiet"])
    publish.publish_all(ch, wh)
    assert transform.run_dbt(["parse", "--quiet"])
    cat = catalog.build(wh, ch)
    catalog.write(wh, cat)
    return wh, ch, cat


def test_the_real_platform_passes_every_policy_check(built):
    wh, ch, cat = built
    results = policy.run(cat, CONF, wh, ch)
    assert {r.check_id: r.findings for r in results if r.status != "passed"} == {}
    assert len(results) == 8


def test_payer_is_restricted_in_the_warehouse_and_confidential_in_clickhouse(built):
    _, _, cat = built
    assert cat.column("raw.payment_transaction.payer_id").classification == "restricted"
    ch_payer = cat.column("clickhouse.fact_payment.payer_id")
    assert (ch_payer.classification, ch_payer.classification_source) == ("confidential", "column")


def test_materialized_view_lineage_is_harvested_from_clickhouse(built):
    _, _, cat = built
    assert any(e.source == "clickhouse.fact_payment" and e.target == "clickhouse.agg_payment_daily"
               and e.via == "materialized_view:mv_payment_daily" for e in cat.edges)


def test_sql_impact_analysis_matches_the_catalogue(built):
    wh, _, cat = built
    for asset in ("raw.returns_submission_line", "raw.payment_transaction", "raw.wb_observation"):
        assert set(catalog.impact(wh, asset)["asset_id"]) == cat.downstream(asset)
    prov = catalog.provenance(wh, "clickhouse.fact_prudential_monthly")
    assert "returns_db.submission_line" in set(prov["asset_id"])
    assert set(prov["owner"].dropna()) >= {"Director of Banking Supervision"}


def test_an_undeclared_table_is_caught(built):
    wh, ch, _ = built
    with wh.begin() as c:
        c.execute(text("CREATE TABLE raw.someone_elses_extract (id int)"))
    try:
        cat = catalog.build(wh, ch)
        found = failed(cat, CONF)
        assert any("raw.someone_elses_extract" in f for f in found["GOV-01"])
        assert any("raw.someone_elses_extract" in f for f in found["GOV-03"])
    finally:
        with wh.begin() as c:
            c.execute(text("DROP TABLE raw.someone_elses_extract"))


def test_a_raw_payer_id_in_clickhouse_is_caught(built):
    wh, ch, _ = built
    from imari.olap import publish
    assert policy.check_pseudonymisation(wh, ch).status == "passed"
    ch.command(f"INSERT INTO {publish.DB}.fact_payment (txn_id, txn_ts, txn_date, payer_id, amount_rwf) "
               f"VALUES (999999999999, '2022-01-05 10:00:00', '2022-01-05', 42, 1)")
    try:
        result = policy.check_pseudonymisation(wh, ch)
        assert result.status == "failed" and "1 rows hold a raw payer id" in result.findings[0]
    finally:
        ch.command(f"ALTER TABLE {publish.DB}.fact_payment DELETE WHERE txn_id = 999999999999 "
                   f"SETTINGS mutations_sync = 1")

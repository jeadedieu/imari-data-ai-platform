"""
World Bank Indicators API (v2): real macroeconomic data, no API key needed.

Two calls per indicator:
  /indicator/{id}                     -> its definition (name, unit, source note)
  /country/{A;B;C}/indicator/{id}     -> its values, page by page

The response is a 2-element JSON list: [paging metadata, records]. Errors come back
as a 1-element list holding a "message". Values can be null (not published yet).
"""
from __future__ import annotations

import logging
from datetime import date

import pandas as pd
import requests
import yaml

from imari import config
from imari.http import SourceError, get_json

log = logging.getLogger("worldbank")
SOURCE = "world_bank_indicators_api_v2"


def load_settings() -> dict:
    return yaml.safe_load((config.CONFIG_DIR / "indicators.yml").read_text(encoding="utf-8"))


def _check(body: object, what: str) -> tuple[dict, list]:
    """Validate the [metadata, records] shape and turn API error messages into exceptions."""
    if isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict) and "message" in body[0]:
        msgs = "; ".join(m.get("value", "") for m in body[0]["message"])
        raise SourceError(f"World Bank API error for {what}: {msgs}")
    if not (isinstance(body, list) and len(body) == 2 and isinstance(body[0], dict)):
        raise SourceError(f"World Bank API changed shape for {what}: {str(body)[:200]}")
    return body[0], body[1] or []          # records can be null when nothing matches


def fetch_indicator_definitions(session: requests.Session, indicator_ids: list[str]) -> pd.DataFrame:
    rows = []
    for ind in indicator_ids:
        _, records = _check(get_json(session, f"{config.WORLD_BANK_API_URL}/indicator/{ind}",
                                     {"format": "json"}), ind)
        if not records:
            raise SourceError(f"Unknown World Bank indicator: {ind}")
        r = records[0]
        rows.append({
            "indicator_id": r["id"], "name": r["name"], "unit": r.get("unit") or None,
            "source_note": r.get("sourceNote") or None,
            "source_organization": r.get("sourceOrganization") or None, "_source": SOURCE,
        })
    return pd.DataFrame(rows)


def fetch_observations(session: requests.Session, indicator_id: str, countries: list[str],
                       first_year: int, last_year: int, per_page: int = 1000) -> pd.DataFrame:
    url = f"{config.WORLD_BANK_API_URL}/country/{';'.join(countries)}/indicator/{indicator_id}"
    rows, page, pages = [], 1, 1
    while page <= pages:
        meta, records = _check(get_json(session, url, {"format": "json", "date": f"{first_year}:{last_year}",
                                                       "per_page": per_page, "page": page}), indicator_id)
        pages = int(meta.get("pages") or 1)
        for r in records:
            rows.append({
                "indicator_id": r["indicator"]["id"],
                "country_iso3": r["countryiso3code"],
                "country_name": r["country"]["value"],
                "year": int(r["date"]),
                "value": r["value"],
                "obs_status": r.get("obs_status") or None,
                "source_last_updated": meta.get("lastupdated") or None,
                "_source": SOURCE,
            })
        page += 1
    df = pd.DataFrame(rows, columns=["indicator_id", "country_iso3", "country_name", "year", "value",
                                     "obs_status", "source_last_updated", "_source"])
    log.info("%s: %d values (%d published) in %d page(s)", indicator_id, len(df),
             int(df["value"].notna().sum()), pages)
    return df


def extract(last_year: int | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Definitions + all observations for the configured indicators and countries."""
    s = load_settings()
    ids = [i["id"] for i in s["indicators"]]
    last_year = last_year or date.today().year
    with requests.Session() as session:
        defs = fetch_indicator_definitions(session, ids)
        obs = pd.concat([fetch_observations(session, i, s["countries"], s["first_year"], last_year)
                         for i in ids], ignore_index=True)
    return defs, obs

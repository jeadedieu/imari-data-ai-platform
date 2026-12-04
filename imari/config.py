"""
Settings in one place. Values come from environment variables / the .env file,
never from the code, so passwords never reach GitHub.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

CONFIG_DIR = ROOT / "config"
SQL_DIR = ROOT / "sql"

DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = os.environ.get("DB_PORT", "5434")
DB_USER = os.environ.get("DB_USER", "imari")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "imari")
OLTP_DB_NAME = os.environ.get("OLTP_DB_NAME", "returns")          # the source system
WAREHOUSE_DB_NAME = os.environ.get("WAREHOUSE_DB_NAME", "imari")  # the warehouse

WORLD_BANK_API_URL = os.environ.get("WORLD_BANK_API_URL", "https://api.worldbank.org/v2")

# ClickHouse (analytics / OLAP). Empty host = skip the ClickHouse steps.
CLICKHOUSE_HOST = os.environ.get("CLICKHOUSE_HOST", "localhost")
CLICKHOUSE_PORT = int(os.environ.get("CLICKHOUSE_PORT", "8123"))
CLICKHOUSE_USER = os.environ.get("CLICKHOUSE_USER", "imari")
CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "imari")
CLICKHOUSE_DB = os.environ.get("CLICKHOUSE_DB", "analytics")

# Secret key for pseudonymising personal identifiers (HMAC-SHA256) before they leave the warehouse.
# Whoever holds the key can re-link pseudonyms to people, so in production it lives in a secrets
# vault held by the custodian, never in code. Changing it changes every pseudonym.
DEV_PSEUDONYMISATION_KEY = "dev-only-key-change-me"
PSEUDONYMISATION_KEY = os.environ.get("PSEUDONYMISATION_KEY", DEV_PSEUDONYMISATION_KEY)


def db_url(database: str) -> str:
    return f"postgresql+psycopg://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{database}"


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                        datefmt="%H:%M:%S")

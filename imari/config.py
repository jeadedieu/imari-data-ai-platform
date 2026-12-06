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


# The data API connects as its own least-privilege role: it can read the certified marts and the
# catalogue, write the audit log, and nothing else (see imari/api/admin.py:ensure_api_role).
API_DB_USER = os.environ.get("API_DB_USER", "imari_api")
DEV_API_DB_PASSWORD = "imari_api_dev"
API_DB_PASSWORD = os.environ.get("API_DB_PASSWORD", DEV_API_DB_PASSWORD)
# The AI agent's SQL runs as this role (SET LOCAL ROLE): it can read the certified marts and nothing
# else, not even the credential or audit tables the API role can reach. Defence in depth.
AGENT_DB_ROLE = os.environ.get("AGENT_DB_ROLE", "imari_reader")
# Signs the API's access tokens. Empty = a random secret per process (tokens die on restart).
JWT_SECRET = os.environ.get("JWT_SECRET", "")


# --- AI (Phases 6-8) ----------------------------------------------------------------------------
# Embeddings run locally: "fastembed" (BGE-small, ~70 MB, downloaded once) or "hashing" (no model,
# no download: used in CI and as an offline fallback; much weaker on paraphrased questions).
EMBEDDER = os.environ.get("EMBEDDER", "fastembed")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
# Where the embedding model is kept. Not the system temp folder, which Windows may clean out.
FASTEMBED_CACHE = os.environ.get("FASTEMBED_CACHE", str(Path.home() / ".cache" / "imari" / "fastembed"))
# Hybrid search: weight of the keyword list in the fusion (vector list = 1.0). 1.0 = plain RRF.
# Choose it with `python -m imari.rag eval`, which compares several weights on your embedder.
RAG_KEYWORD_WEIGHT = float(os.environ.get("RAG_KEYWORD_WEIGHT", "1.0"))
# Who writes the answers: "claude" (Claude Code CLI with your Claude plan), "ollama" (a local model)
# or "extractive" (no LLM: quotes the best matching sentences; used in tests and CI).
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "extractive")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "sonnet")
# Full path to the Claude Code command, if it is not on PATH (e.g. C:\\Users\\you\\.local\\bin\\claude.exe)
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "")
# The LLM judge in evaluations. Empty = same as CLAUDE_MODEL. A different model than the one being
# judged reduces self-preference bias (a model tends to rate its own style of answer higher).
JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")
CORPUS_DIR = ROOT / "corpus"


def db_url(database: str, user: str | None = None, password: str | None = None):
    """Connection URL built from parts, so special characters in passwords are escaped safely."""
    from sqlalchemy.engine import URL
    return URL.create("postgresql+psycopg", username=user or DB_USER, password=password or DB_PASSWORD,
                      host=DB_HOST, port=int(DB_PORT), database=database)


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "huggingface_hub", "urllib3"):        # one line per HTTP request is noise
        logging.getLogger(noisy).setLevel(logging.ERROR)

"""Run dbt (the warehouse/ project) with settings from .env:  python -m imari.transform build"""
from __future__ import annotations

import os
import sys

from imari import config

DBT_DIR = config.ROOT / "warehouse"


def run_dbt(args: list[str]) -> bool:
    from dbt.cli.main import dbtRunner  # imported here: dbt is slow to import
    os.environ.setdefault("DBT_PROFILES_DIR", str(DBT_DIR))
    os.environ.setdefault("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")   # no telemetry leaves the platform
    for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "WAREHOUSE_DB_NAME"):
        os.environ.setdefault(k, str(getattr(config, k)))
    result = dbtRunner().invoke([*args, "--project-dir", str(DBT_DIR)])
    return bool(result.success)


if __name__ == "__main__":
    sys.exit(0 if run_dbt(sys.argv[1:] or ["build"]) else 1)

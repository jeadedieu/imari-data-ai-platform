"""
Shared pieces of the Imari DAGs.

Design rule: the DAG files import ONLY Airflow. Every task runs an Imari command in Imari's own virtual
environment (IMARI_PYTHON), so:
  * Airflow's pinned dependencies and Imari's (dbt, fastembed, SQLAlchemy...) never conflict;
  * the scheduler parses the DAGs in milliseconds (no heavy imports at parse time);
  * the logic lives in tested platform code (imari.pipeline, imari.ops), not in the DAGs.
"""
from __future__ import annotations

import os
import shlex
import subprocess
from datetime import timedelta

from airflow.sdk import Asset

IMARI_HOME = os.environ.get("IMARI_HOME", "/opt/imari/src")            # the repository
IMARI_PYTHON = os.environ.get("IMARI_PYTHON", "/opt/imari/venv/bin/python")
TIMEZONE = "Africa/Kigali"

# Produced by the monthly DAG, consumed by the checks DAG (data-aware scheduling).
CERTIFIED_MARTS = Asset(name="imari_certified_marts", uri="imari://warehouse/mart/fct_prudential_monthly")

# The month a run is about, rendered at run time from the 'reporting_period' task.
PERIOD = "{{ ti.xcom_pull(task_ids='reporting_period') }}"


def imari(module_and_args: str) -> str:
    """A bash command that runs `python -m <module_and_args>` with Imari's interpreter, from the repository."""
    return f"cd {shlex.quote(IMARI_HOME)} && {shlex.quote(IMARI_PYTHON)} -m {module_and_args}"


def raise_alert(context) -> None:
    """on_failure_callback: record a critical alert in the warehouse (and the webhook, if configured).
    Best effort: if even this fails, Airflow still shows the failed task and its log."""
    ti = context["ti"]
    exc = context.get("exception")
    message = f"task failed after {ti.try_number} attempt(s): {type(exc).__name__ if exc else 'error'}: {exc}"[:500]
    cmd = [IMARI_PYTHON, "-m", "imari.ops", "alert", "--severity", "critical",
           "--source", f"{ti.dag_id}.{ti.task_id}", "--message", message]
    try:
        subprocess.run(cmd, cwd=IMARI_HOME, timeout=60, check=False)
    except Exception as err:                                  # noqa: BLE001
        print(f"could not record the alert: {err}")


DEFAULT_ARGS = {
    "owner": "data-platform",
    "retries": 0,                                 # opt in per task: retry only what can fail transiently
    "retry_delay": timedelta(minutes=2),
    "execution_timeout": timedelta(minutes=30),
    "on_failure_callback": raise_alert,
}

# Transient failures (network, a database restarting): retry with exponential backoff.
TRANSIENT = {"retries": 3, "retry_exponential_backoff": True, "max_retry_delay": timedelta(minutes=30)}

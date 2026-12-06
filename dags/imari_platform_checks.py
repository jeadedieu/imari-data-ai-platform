"""
### Imari: platform checks

Runs **every Monday at 07:00 Kigali time, and whenever the certified marts are updated** (data-aware
scheduling: the monthly DAG's `build_marts` task produces the `imari_certified_marts` asset).

| Task | What it does | On failure |
|---|---|---|
| refresh_worldbank | World Bank macro indicators (an external API: can be slow or down) | 4 retries, backoff |
| freshness | alerts if the certified marts lag the months that are due | never fails: stale data is a warning |
| index_documents | re-index the policy documents for the assistant (unchanged documents are skipped) | 1 retry |
| evaluate_baseline | the RAG evaluation with the free extractive baseline (no LLM, no cost) | alert |
| governance | catalogue + policy checks GOV-01..08 | fails the run if policy is violated |

The full LLM evaluation (Claude) is run by hand, not on a schedule: it needs a logged-in Claude plan and
uses your plan's usage, which a scheduler should not spend unattended.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, AssetOrTimeSchedule, CronTriggerTimetable, chain
from imari_common import CERTIFIED_MARTS, DEFAULT_ARGS, TIMEZONE, TRANSIENT, imari

with DAG(
    dag_id="imari_platform_checks",
    description="Reference data, freshness, document index, AI baseline, governance",
    schedule=AssetOrTimeSchedule(timetable=CronTriggerTimetable("0 7 * * 1", timezone=TIMEZONE),
                                 assets=[CERTIFIED_MARTS]),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=3),
    default_args=DEFAULT_ARGS,
    tags=["imari", "governance", "ai"],
    doc_md=__doc__,
) as dag:
    refresh_worldbank = BashOperator(task_id="refresh_worldbank", **{**TRANSIENT, "retries": 4},
                                     bash_command=imari("imari.pipeline --step worldbank"))
    freshness = BashOperator(task_id="freshness", bash_command=imari("imari.ops freshness"))
    index_documents = BashOperator(task_id="index_documents", retries=1,
                                   bash_command=imari("imari.pipeline --step rag"))
    evaluate_baseline = BashOperator(
        task_id="evaluate_baseline",
        bash_command=imari("imari.evaluation run --suite rag --provider extractive --judge none"))
    governance = BashOperator(task_id="governance",
                              bash_command=imari("imari.pipeline --step governance"))

    chain(refresh_worldbank, freshness, index_documents, evaluate_baseline, governance)

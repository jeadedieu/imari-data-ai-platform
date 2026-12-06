"""
### Imari: monthly prudential returns

Runs on the **16th of each month at 06:00 Kigali time**, the day after returns for the previous month are
due (15 calendar days after month end). One run = one reporting month.

| Task | What it does | On failure |
|---|---|---|
| reporting_period | the month this run is about (param `period`, else the month before the run date) | – |
| simulate_source | DEMO ONLY (param `simulate_source`): the simulated banks submit that month | – |
| source_ready | sensor: the returns system is reachable and has returns for the month | waits up to 12 h, then alerts |
| load_returns | incremental load from the returns system (watermark, idempotent) | 3 retries, exponential backoff |
| transform | dbt build: staging + intermediate models and their tests | 1 retry |
| quality | the data quality rules: scorecard and per-return verdicts | no retry (deterministic) |
| quality_gate | per-institution verdict for the month | fails only if returns went unchecked |
| build_marts | certified marts (allow-list: only returns that passed) | 1 retry |
| publish_olap | publish to ClickHouse, reconciled with PostgreSQL | 3 retries, exponential backoff |
| governance | harvest the catalogue, run the policy checks GOV-01..08 | fails the run if policy is violated |

A bank's return that breaks a rule or is missing does **not** fail the run: it is kept out of the marts,
everyone else's data is published, and a warning alert goes to supervisors. A *pipeline* problem fails the
run and raises a critical alert (meta.pipeline_alert, plus a webhook if ALERT_WEBHOOK_URL is set).

Every task is idempotent, so any task or the whole run can be cleared and re-run safely. One run at a time
(`max_active_runs=1`): the steps rebuild shared warehouse tables. Past months: trigger with `period`, or
`airflow backfill create --dag-id imari_monthly_returns --from-date ... --to-date ...`.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.providers.standard.sensors.bash import BashSensor
from airflow.sdk import DAG, CronTriggerTimetable, Param, chain, task
from imari_common import CERTIFIED_MARTS, DEFAULT_ARGS, PERIOD, TIMEZONE, TRANSIENT, imari

with DAG(
    dag_id="imari_monthly_returns",
    description="Load, check, certify and publish one month of prudential returns",
    schedule=CronTriggerTimetable("0 6 16 * *", timezone=TIMEZONE),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=16),
    default_args=DEFAULT_ARGS,
    params={
        "period": Param("", type="string", pattern=r"^(\d{4}-(0[1-9]|1[0-2]))?$",
                        description="Reporting month YYYY-MM. Empty: the month before the run date."),
        "simulate_source": Param(False, type="boolean",
                                 description="DEMO ONLY: let the simulated banks submit that month's returns first."),
    },
    tags=["imari", "returns", "certified-data"],
    doc_md=__doc__,
) as dag:

    @task
    def reporting_period(**context) -> str:
        """The month this run is about: the 'period' param, else the month before the run date."""
        if context["params"].get("period"):
            return context["params"]["period"]
        when = context.get("logical_date") or context["dag_run"].run_after   # manual runs may have no logical date
        last_month = when.replace(day=1) - timedelta(days=1)
        return f"{last_month:%Y-%m}"

    simulate_source = BashOperator(
        task_id="simulate_source",
        bash_command="{% if params.simulate_source %}" + imari(f"imari.ops simulate --period {PERIOD}") +
                     "{% else %}echo 'real banks submit by themselves: nothing to simulate'; exit 99{% endif %}")

    source_ready = BashSensor(
        task_id="source_ready", bash_command=imari(f"imari.ops source-ready --period {PERIOD}"),
        mode="reschedule", poke_interval=timedelta(minutes=30), timeout=timedelta(hours=12),
        trigger_rule="none_failed")               # runs whether or not the demo step was skipped

    load_returns = BashOperator(task_id="load_returns", **TRANSIENT,
                                bash_command=imari("imari.pipeline --step returns"),
                                execution_timeout=timedelta(hours=1))
    transform = BashOperator(task_id="transform", retries=1,
                             bash_command=imari("imari.pipeline --step transform"))
    quality = BashOperator(task_id="quality", bash_command=imari("imari.pipeline --step quality"))
    quality_gate = BashOperator(task_id="quality_gate",
                                bash_command=imari(f"imari.ops quality-gate --period {PERIOD}"))
    build_marts = BashOperator(task_id="build_marts", retries=1, outlets=[CERTIFIED_MARTS],
                               bash_command=imari("imari.pipeline --step marts"))
    publish_olap = BashOperator(task_id="publish_olap", **TRANSIENT,
                                bash_command=imari("imari.pipeline --step publish"))
    governance = BashOperator(task_id="governance",
                              bash_command=imari("imari.pipeline --step governance"))

    chain(reporting_period(), simulate_source, source_ready, load_returns, transform, quality, quality_gate,
          build_marts, publish_olap, governance)

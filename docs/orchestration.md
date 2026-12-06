# Orchestration with Airflow

Two DAGs run the platform on a schedule (Apache Airflow 3.4, in Docker):

| DAG | When | What |
|---|---|---|
| `imari_monthly_returns` | 16th of each month, 06:00 Kigali (the day after returns are due) | load → transform → quality → quality gate → certified marts → ClickHouse → governance, for one reporting month |
| `imari_platform_checks` | Mondays 07:00, **and whenever the certified marts change** | World Bank refresh, freshness check, document index, AI evaluation baseline, governance |

## Start it

```powershell
docker compose --profile airflow up -d --build     # first build: a few minutes
# open http://localhost:8080  (local only: no login; another port: AIRFLOW_PORT=8081 in .env)
```

DAGs start **paused**. To try the monthly DAG: unpause it, then *Trigger* with params
`period = 2026-11` (any closed month) and, for the demo, `simulate_source = true` so the simulated banks
submit that month first. Stop with `docker compose --profile airflow down` (your data stays).

Alerts land in `meta.pipeline_alert`. List them with `python -m imari.ops alerts`. To also post them to a
Slack/Teams channel, set `ALERT_WEBHOOK_URL` in `.env`.

## Design decisions

**Thin DAGs, logic in the platform.** A task is one command (`python -m imari.pipeline --step quality`,
`python -m imari.ops quality-gate --period 2026-11`). The logic stays in tested platform code; the DAG only
says *when*, *in what order* and *what to do on failure*. The same commands run by hand, in CI and in Airflow.

**Two Python environments.** Airflow pins hundreds of dependencies; Imari needs dbt, fastembed and
SQLAlchemy at its own versions. Tasks run Imari's interpreter (`IMARI_PYTHON`, a separate venv in the
image), so the two never conflict, and the DAG files import nothing but Airflow, which keeps parsing fast. A
test enforces this.

**Idempotent tasks.** The load is incremental (a watermark on `updated_at`, upserts), dbt rebuilds
models, quality runs record evidence per run, and marts are rebuilt from certified returns. Clearing a task
or re-running a whole month is safe. `max_active_runs=1` because the steps rebuild shared tables.

**Retry what is transient, not what is deterministic.**

| Task | Retries | Why |
|---|---|---|
| load_returns, publish_olap | 3, exponential backoff (max 30 min) | network or database blips |
| refresh_worldbank | 4, exponential backoff | external API, outside our control |
| transform, build_marts, index_documents | 1 | rare connection failures |
| quality, quality_gate, governance | 0 | the same data gives the same verdict: retrying only delays the alert |

**Pipeline problem vs data problem.**

| | Example | What happens |
|---|---|---|
| Pipeline problem | a task fails after its retries; returns were not checked by the latest quality run | the run **fails**, a **critical** alert is raised (failure callback) |
| Data problem | a bank's return breaks a critical rule, or was not submitted | the run **continues**: that return is withheld (fail closed, per return), everyone else's data is published, supervisors get a **warning** naming the bank and the rule |
| Stale data | the newest certified month is behind what is due | **warning** from the freshness check |

**Waiting without blocking.** `source_ready` is a sensor in *reschedule* mode: between checks (every 30
min, up to 12 h) it gives its worker slot back instead of holding it while it sleeps.

**Data-aware scheduling.** `build_marts` declares the `imari_certified_marts` asset as its output; the checks
DAG is scheduled on that asset *or* weekly, so the AI baseline and governance checks re-run right after new
certified data appears, not up to a week later.

**What is not scheduled.** The Claude evaluation runs by hand: it needs a logged-in Claude plan and uses
its allowance, which an unattended scheduler should not spend.

## Backfill

`catchup=False`: enabling the DAG does not replay every month since `start_date`. To process past months on
purpose, trigger with `period`, or in the container:

```powershell
docker compose exec airflow airflow backfill create --dag-id imari_monthly_returns --from-date 2026-07-01 --to-date 2026-10-31
```

## Tests

- `tests/test_dags.py`, DAG integrity in real Airflow (own CI job): the DAGs load, run their steps in
  order, retry only transient steps, alert on every failure, keep the sensor in reschedule mode, validate the
  `period` parameter, and import nothing from Imari.
- `tests/test_ops.py`: source readiness, the quality gate (clean month, data problem, unchecked returns,
  nothing expected), freshness, and a broken webhook not losing the alert.

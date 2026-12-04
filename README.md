# Imari: a governed data platform with an AI research assistant

*Imari* means "finance" in Kinyarwanda. This project builds, end to end, the kind of
platform a central bank's data science team runs: reliable pipelines into PostgreSQL
and ClickHouse, data quality and governance (DAMA-DMBOK), a secure data API, and an
AI research assistant (RAG + agent) that answers only from governed data and cites
its sources.

> Institutions in the returns system are **fictional** and their figures **synthetic**.
> Macroeconomic data is **real** (World Bank Indicators API).

## Status

| Phase | Scope | Status |
|---|---|---|
| 1 | Sources: OLTP returns system + simulator, World Bank API, incremental extraction | ✅ |
| 2 | Data quality: profiling, business rules, DAMA dimensions, scorecard | ✅ |
| 3 | ClickHouse analytics layer (OLAP) + OLTP vs OLAP benchmark | ⏳ |
| 4 | Governance: glossary, catalogue, ownership, classification, lineage | ⏳ |
| 5 | Secure API serving certified datasets | ⏳ |
| 6 | RAG over policy documents | ⏳ |
| 7 | AI agent with tools and guardrails | ⏳ |
| 8 | AI evaluation: accuracy, hallucination rate, latency, cost | ⏳ |
| 9 | Orchestration, fine-tuning experiment, documentation | ⏳ |

## Phase 1 at a glance

```
Returns system (OLTP, PostgreSQL "returns")          World Bank Indicators API
  institution, report_item, reporting_period            8 indicators x 5 countries
  submission (versioned) + submission_line                   |
  submission_event (append-only)                              |
        |  full refresh (reference)                           |  re-read + upsert
        |  incremental on updated_at (submissions)            |  (captures revisions)
        |  incremental on event_id (events)                   |
        v                                                     v
              Warehouse (PostgreSQL "imari"), schema raw  +  meta.load_log
```

**Design choices worth noting**
- The returns database is normalised and enforces integrity itself: keys, CHECKs, a partial
  unique index (one *current* version per institution and period) and a trigger that rejects
  impossible negative values. A submission is saved in **one transaction**; a rejected upload
  leaves nothing behind except a logged rejection.
- Corrections are **new versions**, never overwrites, so history is auditable.
- Each table uses the extraction strategy that fits it: full refresh, timestamp watermark with
  overlap, or a sequence-id watermark for append-only data.

## Phase 2 at a glance: data quality

```
business requirements  ->  rules registry (YAML)  ->  rules engine  ->  results history  ->  scorecard + verdicts
docs/data-quality/         config/dq_rules.yml        imari/quality/    meta.dq_*            reports/dq_report.html
requirements.md            owner, steward, DAMA                                              int_returns_quality_status
                           dimension, severity                                               (certified / needs_review / rejected)
```

- **13 rules** across the six DAMA dimensions, each traced to a documented business requirement
  (a test fails if a rule points to an undocumented requirement).
- **Two layers of testing:** dbt tests guard technical integrity (keys, relationships); the rules
  engine checks *business* rules owned by the business, with severity, owner and history.
- **Every failing record is stored with its key**, so stewards can fix it at the source.
- **Profiling** (`--step profile`) records nulls, distinct counts, ranges and averages per column.
- **Testing the tests:** the simulator records every error it plants; an integration test proves
  the rules catch **all** of them and that no critical rule flags a clean return
  (on the full history: 25 of 25 caught, 0 false alarms).

## Run it

```bash
docker compose up -d                         # PostgreSQL 16 + pgvector on localhost:5434
python -m venv .venv && .venv\Scripts\activate   # (Linux/macOS: source .venv/bin/activate)
pip install -r requirements-dev.txt
copy .env.example .env                       # (Linux/macOS: cp)
python -m simulator.bank_returns             # institutions submit returns up to today
python -m imari.pipeline                     # load, build (dbt), run quality rules, write the scorecard
pytest                                       # unit tests (integration tests need *_test DBs)
```

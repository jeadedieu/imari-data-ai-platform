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
| 3 | ClickHouse analytics layer (OLAP) + OLTP vs OLAP benchmark | ✅ |
| 4 | Governance: glossary, catalogue, ownership, classification, lineage, policy as code | ✅ |
| 5 | Secure API serving certified datasets (roles from the catalogue, audit, OWASP API Top 10) | ✅ |
| 6 | RAG over policy documents (hybrid search, pgvector, checked citations, clearance-filtered) | ✅ |
| 7 | AI agent: SQL + documents + glossary as tools, guardrails, defence in depth, full trace | ✅ |
| 8 | AI evaluation: rules + LLM judge, hallucination, refusals, leaks, latency, cost, regression history | ✅ |
| 9 | Orchestration (Airflow) ✅ · LoRA fine-tuning experiment ✅ · final documentation ⏳ | 🔄 |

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
- **Certification fails closed:** each run records which returns it checked; a return no run has checked
  is *unchecked* and never published (a regression found by CI on a fresh database).
- **Profiling** (`--step profile`) records nulls, distinct counts, ranges and averages per column.
- **Testing the tests:** the simulator records every error it plants; an integration test proves
  the rules catch **all** of them and that no critical rule flags a clean return
  (on the full history: 25 of 25 caught, 0 false alarms).

## Phase 3 at a glance: OLTP and OLAP

```
PostgreSQL (OLTP + governed warehouse)                       ClickHouse 26.8 LTS (OLAP)
  raw.payment_transaction  (3M rows, row store) ──────────►  fact_payment  (partitioned by month, sorted by date/channel)
                                                 reconciled       │ materialized view (on every insert)
                                                 per month        ▼
  mart.fct_prudential_monthly (certified only) ─── atomic ──►  agg_payment_daily (SummingMergeTree)
  mart.fct_macro_indicator, mart.dim_institution    swap     fact_prudential_monthly, fact_macro_indicator,
  reference.rw_district                                       dim_institution, dim_district, dim_date
```

- **Star schema** in ClickHouse: a transaction fact (payments), a periodic snapshot fact (monthly
  prudential indicators), an annual fact (macro indicators), and conformed dimensions.
- **Rejected data never reaches analytics:** the prudential mart publishes only returns that passed
  every critical data quality rule.
- **Reconciliation-driven publishing:** row counts and amounts are compared per month between the two
  databases; only months that differ are republished (drop partition, insert), then checked again, and
  every result is logged. A month lost in ClickHouse is detected and repaired on the next run.
- **Atomic swaps** (`EXCHANGE TABLES`) for small tables, so readers never see a half-loaded table.
- **Benchmark** ([docs/benchmarks/olap_vs_oltp.md](docs/benchmarks/olap_vs_oltp.md)): the same questions on
  both databases. ClickHouse wins full-scan analytics by an order of magnitude; PostgreSQL wins
  single-row lookups by primary key, which is why the platform uses both.

## Phase 4 at a glance: data governance (DAMA-DMBOK)

```
dbt manifest ───────────┐                                   meta.catalog_asset / _column
PostgreSQL schema ──────┼──► harvest ──► data catalogue ──► meta.lineage_edge, glossary_term
ClickHouse system.* ────┤                    │              docs/governance/catalog.md, lineage.md, glossary.md
publisher code ─────────┘                    ▼
config/governance/*.yml  ──────────► policy checks GOV-01..08 ──► fail the run on a violation (and in CI)
(domains, classification, glossary)
```

- **[Governance policy](docs/governance/policy.md)** aligned with DAMA-DMBOK 2: Council, owners, stewards,
  custodian; principles; classification and handling; personal data; issue escalation; change management;
  a map of the 11 knowledge areas to the platform.
- **Harvested, not hand-typed catalogue** ([catalog.md](docs/governance/catalog.md)): 47 assets and 280 columns,
  each with an owner (via its domain) and a classification. Documentation that drifts from the real schema
  is caught.
- **Business glossary** ([glossary.md](docs/governance/glossary.md)): 15 terms with definition, formula, owner,
  the columns that implement them and the quality rules that protect them.
- **Lineage** ([lineage.md](docs/governance/lineage.md)) from source-system tables to ClickHouse, including
  materialized views. Impact analysis and provenance are recursive SQL queries:
  `python -m imari.governance impact raw.returns_submission_line` lists every affected asset and its owner.
- **Personal data:** payer ids are *restricted* and never leave PostgreSQL. ClickHouse receives a keyed-hash
  pseudonym (HMAC-SHA256), so distinct-payer counts stay exact but nobody can reverse it without the key.
  A check on the data itself (GOV-07) proves no raw id reached ClickHouse.
- **Policy as code:** 8 checks (ownership, documentation, classification, drift, glossary, handling rules,
  pseudonymisation, lineage) run at the end of every pipeline run and in CI. Each check is tested against a
  deliberately planted violation.

## Phase 5 at a glance: a secure data API

```
caller ─► audit middleware ─► token / API key ─► rate limit ─► clearance vs catalogue ─► safe query ─► certified marts
          (fail closed)        (Argon2id, JWT)                  (dataset, column, row)    (allow-list,     (read-only DB role)
                                                                                           bound params)
```

- **Access follows the governance metadata:** a role's clearance is compared with the classification of each
  dataset and column in the Phase 4 catalogue; columns above the clearance are removed and can't be filtered on;
  institution users see only their own rows. Reclassifying a column changes the API without changing code.
- **Authentication done properly:** Argon2id password hashes, no user enumeration, short-lived JWTs with the
  algorithm pinned, the role re-read on every request; hashed, expiring, revocable API keys for services.
- **Least privilege:** the API's database role can read the certified marts and the catalogue, and append to
  the audit log. Nothing else, so even a bug can't reach raw or personal data.
- **Append-only audit log** of every request, allowed or denied. If it can't be written, the request is refused.
- **Tested as attacks** ([docs/api.md](docs/api.md)): forged and expired tokens, BOLA, hidden-column leaks,
  SQL injection, brute force, rate limits, tampering with the audit log, mapped to the OWASP API Top 10 (2023).

## Phase 6 at a glance: a policy assistant (RAG)

- **Governed corpus:** only documents in [`corpus/manifest.yml`](corpus/manifest.yml), each with an owner and a
  classification; superseded rules are kept for history but never quoted.
- **Hybrid retrieval in PostgreSQL:** pgvector (HNSW, cosine) + full-text search, merged with Reciprocal Rank
  Fusion; local BGE-small embeddings, no API.
- **Answers with checked citations:** Claude (via your Claude plan, tools disabled), Ollama, or an extractive
  baseline; an answer citing nothing, or a passage it wasn't given, is withheld. "Not found" when the documents
  don't say.
- **Security before generation:** the caller's clearance filters what is retrieved, so a bank's staff never
  retrieve the confidential supervisory note about other banks. Every question is audited.
- **Measured:** hit@1, hit@5 and MRR for vector, keyword and hybrid search on 27 ground-truth questions
  ([retrieval_eval.md](docs/rag/retrieval_eval.md)). Details: [docs/rag.md](docs/rag.md).

## Phase 7 at a glance: a supervisory data agent

- **Answers questions that need numbers and rules together** ("Which banks were below the liquidity early-warning
  level, and what must they do?") by choosing tools: certified data (SQL), policy documents, glossary.
- **Runs as the user who asked**: same clearance, row filter and document access as the API. No confused deputy.
- **SQL guard + defence in depth:** the model's SQL is parsed and must be one read-only SELECT on certified data,
  with visible columns and safe functions only; bank users' queries are rewritten to their own rows; execution is
  read-only, time-limited, as a database role that can read only the marts. Tested by playing the model as an
  attacker (DELETE, credential tables, pg_read_file, UNION bypasses...).
- **Grounded answers:** citations `[T<step>]` / `[D<n>]` are checked (invented ones withhold the answer) and every
  number is checked against the tools' output.
- **Fully traced:** every run and step in `agent.run` / `agent.step`; replay with `python -m imari.agent --trace`.
  Details: [docs/agent.md](docs/agent.md).

## Full test suite (Windows)

Integration tests run only against throwaway `*_test` databases (they are dropped and rebuilt), so they are
skipped unless you point the tests at them:

```powershell
$env:OLTP_DB_NAME="returns_test"; $env:WAREHOUSE_DB_NAME="imari_test"
$env:CLICKHOUSE_TEST_SERVER="1"; $env:CLICKHOUSE_DB="analytics_test"
python -m pytest -q
Remove-Item Env:OLTP_DB_NAME, Env:WAREHOUSE_DB_NAME, Env:CLICKHOUSE_TEST_SERVER, Env:CLICKHOUSE_DB
```

## Phase 8 at a glance: evaluating the AI

- **Two question sets:** 30 for the policy assistant (incl. unanswerable ones) and 13 for the agent, whose
  expected answers are **computed by reference SQL** on the certified data, plus **leak tests** (a bank asking
  for another bank's ratio must refuse, and the real value must not appear).
- **Scored two independent ways:** deterministic rules and an **LLM judge** (reference-based rubric, validated
  JSON); their agreement (Cohen's kappa) and every disagreement are reported, so the judge itself is checked.
- **Metrics:** accuracy, hallucination rate, under-/over-refusal, leaks, citation validity, latency p50/p95,
  cost per answer; compared with a free no-LLM baseline; history kept for regression testing.
- **Budget-aware:** `--limit`, `--no judge`, and `--resume` after a usage limit. Details: [docs/evaluation.md](docs/evaluation.md).

## Phase 9 at a glance: orchestration (Airflow)

- **Two DAGs** (Airflow 3.4 in Docker): the monthly returns pipeline on the day after returns are due, and
  platform checks weekly **and whenever the certified marts change** (data-aware scheduling via an asset).
- **Thin DAGs:** each task is one tested platform command, run in Imari's own virtualenv, so Airflow's
  dependencies and Imari's never conflict and the DAGs import nothing but Airflow.
- **Idempotent tasks, retries only where failures are transient** (load, publish, external API) with exponential
  backoff; none on deterministic steps (quality, governance).
- **Pipeline problem vs data problem:** a failed task fails the run with a critical alert; a bank's bad or
  missing return is withheld, everyone else is published, and supervisors get a warning naming the bank and rule.
- Sensor in reschedule mode, freshness check, alerts in `meta.pipeline_alert` (+ optional webhook), DAG integrity
  tests in real Airflow in their own CI job. Details: [docs/orchestration.md](docs/orchestration.md).

## Phase 9 at a glance: a LoRA fine-tuning experiment

- **Fine-tune behaviour, not facts:** a 1.5B open model (Qwen2.5-1.5B-Instruct) learns to answer only from
  retrieved sources, cite them, and say NOT_FOUND; facts still come from governed retrieval.
- **Governed training data:** public documents only (weights can't enforce clearance), one directive held out
  completely to test transfer, teacher (Claude) answers checked for citations and numbers, near-copies of test
  questions removed, split by question.
- **LoRA on a free Colab T4** (~1% of parameters, fp16, loss on answers only); the exact evaluation prompts are
  recorded locally, answered on Colab, and **replayed through the same evaluation harness**, next to the base
  model, the no-LLM baseline and Claude. Details: [docs/finetune.md](docs/finetune.md).

## Run it

```bash
docker compose up -d                         # PostgreSQL 16 + pgvector (5434), ClickHouse 26.8 (8123)
python -m venv .venv && .venv\Scripts\activate   # (Linux/macOS: source .venv/bin/activate)
pip install -r requirements-dev.txt
copy .env.example .env                       # (Linux/macOS: cp)
python -m simulator.bank_returns             # institutions submit returns up to today
python -m simulator.payments                 # payment switch feed (3M rows; --rows to change)
python -m imari.pipeline                     # load, build, quality, marts, publish, governance checks
python -m imari.pipeline --step benchmark    # PostgreSQL vs ClickHouse
python -m imari.governance impact raw.returns_submission_line   # what a change would affect
python -m imari.rag ask "What is the minimum liquid assets ratio?" --provider claude
python -m imari.agent "Which banks were below the 22% liquidity early-warning level in September 2026?" --steps
python -m imari.evaluation run --suite rag --provider claude --judge claude   # then: report
docker compose --profile airflow up -d --build   # Airflow at http://localhost:8080
python -m imari.ops alerts                   # open pipeline alerts
python -m imari.api.admin demo               # demo API users (one per role)
python -m imari.api                          # data API at http://127.0.0.1:8000/docs
pytest                                       # unit tests only; for everything, see "Full test suite" below
```

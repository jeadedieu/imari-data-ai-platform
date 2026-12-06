-- =============================================================================
-- Evaluation runs: every answer the assistants gave on the evaluation sets, how the rules and
-- the LLM judge scored it, and what it cost. Kept so quality can be compared over time
-- (a new prompt, model or retrieval setting must not make things worse: regression testing).
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS eval;

CREATE TABLE IF NOT EXISTS eval.run (
    run_id          uuid PRIMARY KEY,
    started_at      timestamptz NOT NULL DEFAULT now(),
    suites          text[] NOT NULL,
    provider        text NOT NULL,
    judge           text,                   -- NULL = no LLM judge
    settings        jsonb NOT NULL          -- embedder, keyword weight, model... (what was evaluated)
);

CREATE TABLE IF NOT EXISTS eval.result (
    run_id          uuid NOT NULL REFERENCES eval.run (run_id) ON DELETE CASCADE,
    suite           text NOT NULL,          -- rag | agent
    item_id         text NOT NULL,
    question        text NOT NULL,
    asked_as        text NOT NULL,
    answer          text,
    outcome         text NOT NULL,          -- answered | refused | withheld | error
    expected        text NOT NULL,          -- answer | refusal
    rule_correct    boolean NOT NULL,
    rule_label      text NOT NULL,          -- correct | incorrect | correct_refusal | over_refusal | under_refusal | leak
    judge_correct   boolean,
    judge_grounded  boolean,
    judge_reason    text,
    citations_valid boolean,
    latency_ms      numeric(12, 1),
    cost_usd        numeric(10, 5),
    details         jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, suite, item_id)
);

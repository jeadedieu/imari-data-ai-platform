-- =============================================================================
-- AI agent: a full trace of every run and every step (AI observability and audit).
-- Who asked what, which tools the agent used with which arguments, what it saw,
-- what it answered, how long it took and what it cost.
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS agent;

CREATE TABLE IF NOT EXISTS agent.run (
    run_id              uuid PRIMARY KEY,
    started_at          timestamptz NOT NULL DEFAULT now(),
    principal           text NOT NULL,          -- the user the agent acted for (never more rights than them)
    role                text NOT NULL,
    question            text NOT NULL,
    model               text,
    status              text NOT NULL,          -- answered | unverified | refused | step_limit | failed
    answer              text,
    steps               integer NOT NULL DEFAULT 0,
    tool_calls          integer NOT NULL DEFAULT 0,
    latency_ms          numeric(12, 1),
    cost_usd            numeric(10, 5),         -- estimate reported by the model client
    citations_valid     boolean,
    unverified_numbers  jsonb NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_agent_run_principal ON agent.run (principal, started_at);

CREATE TABLE IF NOT EXISTS agent.step (
    run_id              uuid NOT NULL REFERENCES agent.run (run_id) ON DELETE CASCADE,
    step_no             integer NOT NULL,
    thought             text,                   -- the model's stated reason for the step
    action              text NOT NULL,          -- tool name, final_answer, or invalid
    input               jsonb,
    observation         text,                   -- what the tool returned to the model (truncated)
    ok                  boolean NOT NULL,
    latency_ms          numeric(12, 1),
    PRIMARY KEY (run_id, step_no)
);

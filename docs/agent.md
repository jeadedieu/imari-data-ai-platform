# Supervisory data agent

An AI agent that answers questions needing **both numbers and rules**, such as
*"Which banks were below the liquidity early-warning level in September 2026, and what must they do?"*.
It decides which tools to use, runs them **as the user who asked**, and must cite its evidence.

```
question ─► model: {"thought", "action", "input"} ─► code validates ─► tool runs as the user ─► observation
               ▲                                                                                  │
               └──────────────────────── transcript (all steps so far) ◄─────────────────────────┘
           ... until final_answer ─► citation check + number check ─► answer (or withheld) ─► trace stored
```

## Run it

```powershell
python -m imari.agent "Which banks were below the 22% liquidity early-warning level in September 2026, and what must they do?" --steps
python -m imari.agent "What is my NPL ratio trend in 2026?" --as institution:B001
python -m imari.agent --trace <run_id>          # replay any run, step by step
```

Or through the API: `POST /agent` (logged in), then `GET /agent/runs/{run_id}` for the trace.
The model is Claude through your Claude plan (`LLM_PROVIDER=claude`) or a local model (`ollama`).

## Tools

| Tool | What it does | Safeguards |
|---|---|---|
| `list_datasets` | certified datasets and columns the user may see, with meaning from the catalogue | clearance from the Phase 4 catalogue |
| `run_sql` | a read-only `SELECT` on those datasets | SQL guard (below), reader role, timeout, row cap |
| `search_documents` | policy passages (Phase 6 retriever) | only documents the user may read; superseded excluded |
| `glossary` | agreed definition and formula of a business term | read-only |

## Guardrails

| Risk | Control | Test |
|---|---|---|
| The model writes harmful SQL (by mistake or because a prompt injection told it to) | SQL is **parsed** (sqlglot): one statement, `SELECT` only, no `INTO`, no locks, only certified datasets and visible columns, only allow-listed functions | `test_the_sql_guard_refuses_anything_but_safe_reads` (14 attacks) |
| A guard bug lets something through | Queries run in a **read-only transaction**, with a **statement timeout**, as `imari_reader`: a database role that can read the marts and **nothing else**, not even the credential tables the API role can read | `test_defence_in_depth_the_database_refuses_even_if_the_guard_were_bypassed` |
| The agent acts with more rights than its user ("confused deputy") | Every tool runs as the calling user: same clearance, same row filter, same document access as the API | `test_a_viewer_cannot_query_confidential_data` |
| A bank's staff reach other banks' rows through a JOIN, UNION or subquery | Every reference to a dataset is **rewritten** into a subquery filtered to their institution | `test_row_filter_survives_joins_unions_and_subqueries`, `test_a_bank_only_ever_sees_its_own_rows_and_public_documents` |
| Hallucinated facts | Rules must come from `search_documents` and figures from `run_sql`; the answer must cite `[T<step>]` / `[D<n>]`; citations to evidence never received **withhold the answer**; numbers not found in the evidence are flagged | `test_invented_citations_are_withheld_and_unsupported_numbers_flagged` |
| Prompt injection in data or documents | Tool output is fenced in `<observation>` tags and declared to be data; the tools are read-only, so an injected instruction has nothing harmful to call | `test_tool_output_is_shown_to_the_model_as_fenced_data` |
| Runaway loops and cost | At most 8 steps and 240 seconds per run; format errors are corrected once, then the run fails | `test_the_step_limit_stops_a_looping_model`, `test_format_errors_are_corrected_or_end_the_run` |
| No accountability | Every run and step is stored (`agent.run`, `agent.step`): who, question, each tool call and its result, answer, status, latency, estimated cost. Only the asker and auditors can read a trace | `test_a_full_run_answers_with_citations_and_is_traced`, `test_agent_api_runs_as_the_caller_and_protects_traces` |

## Design choices

- **A hand-written loop, not a framework.** About 200 lines, with nothing hidden: what the model sees,
  what it may do and what is checked are all visible and testable. The same loop runs Claude, Ollama or a
  scripted model, so tests are deterministic and can play the model as an attacker. Frameworks (the
  Claude Agent SDK, LangGraph) add streaming, parallel tool calls and session memory. Use one when you need
  those; the guardrails stay in the tools either way.
- **Stateless steps.** Each step is a fresh model call carrying the full transcript. Simple and auditable;
  the cost is that the transcript is re-sent every step (observations are truncated to keep it bounded).
- **JSON in text, parsed tolerantly but validated strictly**, instead of a provider-specific function-calling
  API: it works with any model, and an invalid step is returned to the model as an error it can fix.
- **SQL instead of a fixed set of queries.** The agent can answer questions nobody anticipated (trends,
  rankings, comparisons), which is the point of an agent. The safety comes from the guard and the database
  role, not from limiting what the model can ask.

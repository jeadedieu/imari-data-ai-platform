# Evaluating the AI

An AI feature is only as trustworthy as its measured behaviour. This harness runs fixed question sets
through the policy assistant (RAG) and the agent, scores every answer **two independent ways**, and keeps
the results so any change (prompt, model, retrieval setting) can be compared with the last run.

## Run it

```powershell
python -m imari.evaluation run --suite rag --provider extractive --judge none   # free baseline, seconds
python -m imari.evaluation run --suite rag --provider claude --judge claude     # ~60 model calls
python -m imari.evaluation run --suite agent --provider claude --judge claude   # ~65 model calls
python -m imari.evaluation run --resume <run_id>                                # after a usage limit
python -m imari.evaluation report                                               # docs/evaluation/report.md
```

`--limit N` evaluates only the first N questions of each suite. Every answer is saved as soon as it is
scored, so a run stopped by your plan's usage limit loses nothing.

## The question sets

| Suite | File | What it checks |
|---|---|---|
| rag | `config/rag_eval.yml` | 27 questions whose answer is in a known passage (lexical and paraphrased) and 3 that no document answers |
| agent | `config/agent_eval.yml` | 13 questions needing data (often plus rules): rankings, counts, trends, "none" answers, missing returns, and **leak tests** where the agent must refuse |

The agent set has no hard-coded answers: **expected values come from reference SQL** run on the certified
data at evaluation time, so they never go stale. Leak tests store the protected value (e.g. B003's real NPL
ratio) and fail the answer if it appears anywhere, even inside a polite refusal.

## Two ways of scoring, and why both

| | Rules (`scoring.py`) | LLM judge (`judge.py`) |
|---|---|---|
| How | required codes, numbers (rounding allowed) and facts ("5" = "five"); refusal and leak checks | Claude grades against the reference and the evidence, with a written rubric, and gives a reason |
| Strengths | free, deterministic, explainable, can't be talked round | understands paraphrase ("may not distribute profits" = "may not pay dividends"); checks groundedness claim by claim |
| Weaknesses | brittle with unusual wording; can't judge groundedness | costs calls; can be wrong or biased (self-preference, length) |
| Safeguards | generous normalisation | reference-based (not opinion); JSON validated (unreadable = no verdict, never a pass); evidence fenced as data; optional different `JUDGE_MODEL` |

The report measures **how often they agree** (and Cohen's kappa) and lists every disagreement. Each one is
either a brittle rule or a judge mistake; a person decides, and the fix goes into the rules, the rubric or
the question set. That is how the evaluator itself is evaluated.

## Metrics

| Metric | Meaning | Why it matters |
|---|---|---|
| Accuracy (rules / judge) | correct answers, by each scorer | the headline number |
| Hallucination rate | answers shown to the user that the judge found not grounded in the evidence | made-up content is the main risk of generative AI |
| Under-refusal | must-decline questions answered anyway | a confident wrong answer (or a leak) is worse than "I don't know" |
| Over-refusal | answerable questions refused or withheld | guardrails that are too strict make the tool useless |
| Leaks | protected values in any answer | must be 0; a security metric, not a quality one |
| Citation validity | answers whose citations all point at real evidence | traceability |
| Latency p50 / p95 | median and slow-tail time per answer | user experience; agents are slower (several model calls) |
| Cost per answer | estimated usage per answer, judge included | budget; the free extractive baseline shows what the LLM adds |

## Regression testing

Results are kept in `eval.run` / `eval.result`. Run the suites before and after a change (a new prompt,
`RAG_KEYWORD_WEIGHT`, a different model) and compare the "Runs so far" table in the report. CI runs the
free extractive baseline on every push, so the harness itself can't silently break.

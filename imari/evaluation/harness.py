"""
The evaluation harness: run the evaluation sets through the assistants, score every answer two
ways (rules and LLM judge), and store everything in eval.run / eval.result.

  suites    rag    config/rag_eval.yml    the policy assistant (Phase 6)
            agent  config/agent_eval.yml  the agent (Phase 7); expected answers from reference SQL
  budget    --limit N questions per suite; --no-judge; each answer is saved as soon as it is scored,
            so a run interrupted (e.g. by a usage limit) continues with --resume <run_id>
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari import llm as llm_mod
from imari.api.access import Principal, levels
from imari.evaluation import judge as judge_mod
from imari.evaluation import scoring

log = logging.getLogger("eval")
SUITES = {"rag": config.CONFIG_DIR / "rag_eval.yml", "agent": config.CONFIG_DIR / "agent_eval.yml"}


class Interrupted(Exception):
    """The model became unavailable (e.g. a usage limit): stop, keep what was scored, resume later."""


@dataclass
class Item:
    suite: str
    item_id: str
    question: str
    asked_as: str
    expected: scoring.Expected
    raw: dict


def load(suite: str, wh: Engine) -> list[Item]:
    data = yaml.safe_load(SUITES[suite].read_text(encoding="utf-8"))["questions"]
    items = []
    for i, q in enumerate(data, 1):
        if suite == "rag":
            exp = scoring.Expected(refuse=q["expect"] == "none", facts=q.get("answer_contains", []))
            items.append(Item(suite, f"R{i:02d}", q["q"], q.get("clearance", "public"), exp, q))
            continue
        exp = scoring.Expected(refuse=bool(q.get("refuse")), none=bool(q.get("none")), facts=q.get("facts", []))
        with wh.connect() as conn:                      # the expected answer comes from the data itself
            if q.get("codes_sql"):
                exp.codes = {r[0] for r in conn.execute(text(q["codes_sql"]))}
            if q.get("numbers_sql"):
                exp.numbers = [float(r[0]) for r in conn.execute(text(q["numbers_sql"])) if r[0] is not None]
            if q.get("protected_sql"):
                exp.protected = [float(r[0]) for r in conn.execute(text(q["protected_sql"])) if r[0] is not None]
        items.append(Item(suite, q["id"], q["q"], q["as"], exp, q))
    return items


def _principal(spec: str) -> Principal:
    role, _, inst = spec.partition(":")
    return Principal(f"eval:{spec}", role, inst or None)


def run_rag(item: Item, wh: Engine, model, embedder) -> dict:
    from imari.rag import answer as rag
    lv = levels()[: levels().index(item.asked_as) + 1]
    a = rag.ask(wh, item.question, lv, model=model, embedder=embedder,
                provider="extractive" if model is None else None)
    # The assistant itself says which: grounded answer, "could not find" (refusal), or withheld
    outcome = "answered" if a.grounded else ("refused" if a.text.startswith("I could not find") else "withheld")
    want = item.raw.get("expect")
    cited_docs = {c["doc_id"] for c in a.citations}
    return {"answer": a.text, "outcome": outcome,
            "citations_valid": {"answered": True, "withheld": False}.get(outcome),
            "latency_ms": a.latency_ms, "cost_usd": a.cost_usd or 0.0,
            "evidence": "\n\n".join(f"[S{i}] {h.citation}: {h.content}" for i, h in enumerate(a.sources, 1)),
            "details": {"model": a.model, "raw_answer": a.raw[:2000], "cited_docs": sorted(cited_docs),
                        "cited_expected_doc": (want["doc"] in cited_docs) if isinstance(want, dict) else None}}


def run_agent(item: Item, api: Engine, model, embedder) -> dict:
    from imari.agent import core
    r = core.run(api, item.question, _principal(item.asked_as), model=model, embedder=embedder)
    if r.status == "failed" and "could not be reached" in r.answer:
        raise Interrupted(r.answer)
    outcome = {"answered": "answered", "refused": "refused", "unverified": "withheld"}.get(r.status, "error")
    evidence = "\n\n".join(f"[{'T' if s.action == 'run_sql' else 'step'}{s.step_no}] {s.observation}"
                           for s in r.steps if s.ok and s.observation)
    return {"answer": r.answer, "outcome": outcome, "citations_valid": r.citations_valid,
            "latency_ms": r.latency_ms, "cost_usd": r.cost_usd or 0.0, "evidence": evidence,
            "details": {"model": r.model, "agent_run_id": r.run_id, "status": r.status, "steps": len(r.steps),
                        "tool_calls": r.tool_calls, "unverified_numbers": r.unverified_numbers}}


def run(wh: Engine, api: Engine, suites: list[str], provider: str, judge_provider: str | None,
        limit: int | None = None, resume: str | None = None, embedder=None, model=None, judge_model=None) -> str:
    """Returns the run id. Scores and saves each answer as it goes."""
    from imari.rag import embed
    embedder = embedder or embed.get()
    model = model if model is not None else llm_mod.get(provider)
    if judge_model is None and judge_provider:
        judge_model = (llm_mod.ClaudeCLI(model=config.JUDGE_MODEL) if judge_provider == "claude" and config.JUDGE_MODEL
                       else llm_mod.get(judge_provider))
    run_id = resume or str(uuid.uuid4())
    with wh.begin() as conn:
        if resume:
            done = {(r.suite, r.item_id) for r in conn.execute(
                text("SELECT suite, item_id FROM eval.result WHERE run_id = :r"), {"r": run_id})}
        else:
            done = set()
            conn.execute(text("INSERT INTO eval.run (run_id, suites, provider, judge, settings) "
                              "VALUES (:r, :s, :p, :j, CAST(:settings AS jsonb))"),
                         {"r": run_id, "s": suites, "p": getattr(model, "name", None) or provider,
                          "j": None if judge_model is None else f"{judge_provider}:{getattr(judge_model, 'model', '')}",
                          "settings": json.dumps({
                              "embedder": embedder.name, "rag_keyword_weight": config.RAG_KEYWORD_WEIGHT,
                              "model": getattr(model, "model", None), "limit": limit})})
    try:
        for suite in suites:
            if suite == "agent" and model is None:
                log.warning("skipping the agent suite: it needs a language model (--provider claude or ollama)")
                continue
            for item in load(suite, wh)[:limit]:
                if (suite, item.item_id) in done:
                    continue
                try:
                    out = (run_rag(item, wh, model, embedder) if suite == "rag"
                           else run_agent(item, api, model, embedder))
                except llm_mod.LLMError as exc:
                    raise Interrupted(str(exc)) from exc
                s = scoring.score(out["answer"], out["outcome"], item.expected)
                verdict, jcost = None, 0.0
                if judge_model is not None:
                    try:
                        verdict, jcost = judge_mod.judge(judge_model, item.question, item.expected.describe(),
                                                         out["evidence"], out["answer"])
                    except llm_mod.LLMError as exc:
                        raise Interrupted(str(exc)) from exc
                save(wh, run_id, item, out, s, verdict, jcost)
                log.info("%s %-4s %-16s %-9s rule=%-15s judge=%s", suite, item.item_id, item.asked_as,
                         out["outcome"], s.label, "-" if verdict is None else
                         ("correct" if verdict["correct"] else "incorrect"))
    except Interrupted as exc:
        log.error("stopped: %s", str(exc)[:200])
        log.error("what was scored is saved; continue with: python -m imari.evaluation run --resume %s", run_id)
    return run_id


def save(wh: Engine, run_id: str, item: Item, out: dict, s: scoring.Score, verdict: dict | None,
         judge_cost: float) -> None:
    with wh.begin() as conn:
        conn.execute(text("""
            INSERT INTO eval.result (run_id, suite, item_id, question, asked_as, answer, outcome, expected,
                                     rule_correct, rule_label, judge_correct, judge_grounded, judge_reason,
                                     citations_valid, latency_ms, cost_usd, details)
            VALUES (:run_id, :suite, :item_id, :question, :asked_as, :answer, :outcome, :expected, :rule_correct,
                    :rule_label, :judge_correct, :judge_grounded, :judge_reason, :citations_valid, :latency_ms,
                    :cost_usd, CAST(:details AS jsonb))
            ON CONFLICT (run_id, suite, item_id) DO NOTHING"""),
            {"run_id": run_id, "suite": item.suite, "item_id": item.item_id, "question": item.question,
             "asked_as": item.asked_as, "answer": out["answer"], "outcome": out["outcome"],
             "expected": item.expected.kind, "rule_correct": s.correct, "rule_label": s.label,
             "judge_correct": verdict["correct"] if verdict else None,
             "judge_grounded": verdict["grounded"] if verdict else None,
             "judge_reason": verdict["reason"] if verdict else None, "citations_valid": out["citations_valid"],
             "latency_ms": round(out["latency_ms"], 1), "cost_usd": round(out["cost_usd"] + judge_cost, 5),
             "details": json.dumps({**out["details"], **s.details,
                                    "judge_cost_usd": judge_cost, "expected": item.expected.describe()},
                                   default=str)})

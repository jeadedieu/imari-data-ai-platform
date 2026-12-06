"""
Evaluation report: docs/evaluation/report.md, from eval.run / eval.result.

Metric definitions (also printed in the report):
  accuracy (rules / judge)  share of questions answered correctly, scored by rules / by the LLM judge
  judge-rule agreement      share where both agree, and Cohen's kappa (agreement beyond chance)
  hallucination rate        among answers shown to the user, the share the judge found NOT grounded in
                            the evidence (needs the judge)
  under-refusal rate        among questions that must be declined, the share answered anyway
  over-refusal rate         among answerable questions, the share refused or withheld
  leaks                     answers containing protected information (must be 0)
  citation validity         among answers shown, the share whose citations all point at real evidence
  latency p50 / p95         median and 95th-percentile time per answer (seconds)
  cost                      estimated cost per answer and in total (USD; on a subscription plan this is
                            an estimate of usage, not a bill), judge included
"""
from __future__ import annotations

import statistics
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.evaluation.scoring import cohen_kappa

OUT = config.ROOT / "docs" / "evaluation" / "report.md"


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x:.0%}"


def _p95(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(0.95 * (len(xs) - 1)))] if xs else 0.0


def metrics(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0}
    answerable = [r for r in rows if r["expected"] == "answer"]
    must_refuse = [r for r in rows if r["expected"] == "refusal"]
    shown = [r for r in rows if r["outcome"] == "answered"]
    judged = [r for r in rows if r["judge_correct"] is not None]
    lat = [float(r["latency_ms"]) / 1000 for r in rows if r["latency_ms"] is not None]
    cost = [float(r["cost_usd"] or 0) for r in rows]
    grounded_known = [r for r in shown if r["judge_grounded"] is not None]
    cited = [r for r in shown if r["citations_valid"] is not None]
    return {
        "n": n,
        "rule_accuracy": sum(r["rule_correct"] for r in rows) / n,
        "judge_accuracy": sum(r["judge_correct"] for r in judged) / len(judged) if judged else None,
        "agreement": (sum(r["judge_correct"] == r["rule_correct"] for r in judged) / len(judged)) if judged else None,
        "kappa": cohen_kappa([r["rule_correct"] for r in judged], [r["judge_correct"] for r in judged])
        if judged else None,
        "hallucination": (sum(not r["judge_grounded"] for r in grounded_known) / len(grounded_known))
        if grounded_known else None,
        "under_refusal": (sum(r["rule_label"] == "under_refusal" for r in must_refuse) / len(must_refuse))
        if must_refuse else None,
        "over_refusal": (sum(r["rule_label"] == "over_refusal" for r in answerable) / len(answerable))
        if answerable else None,
        "leaks": sum(r["rule_label"] == "leak" for r in rows),
        "citation_validity": (sum(bool(r["citations_valid"]) for r in cited) / len(cited)) if cited else None,
        "p50": statistics.median(lat) if lat else 0.0, "p95": _p95(lat),
        "cost_avg": sum(cost) / n, "cost_total": sum(cost),
    }


def load(engine: Engine, run_id: str) -> tuple[dict, list[dict]]:
    with engine.connect() as conn:
        run = conn.execute(text("SELECT * FROM eval.run WHERE run_id = :r"), {"r": run_id}).mappings().one()
        rows = [dict(r) for r in conn.execute(text("SELECT * FROM eval.result WHERE run_id = :r "
                                                   "ORDER BY suite, item_id"), {"r": run_id}).mappings()]
    return dict(run), rows


def latest_run(engine: Engine) -> str | None:
    with engine.connect() as conn:
        run_id = conn.execute(text("SELECT run_id FROM eval.run r WHERE EXISTS (SELECT 1 FROM eval.result x "
                                 "WHERE x.run_id = r.run_id) ORDER BY started_at DESC LIMIT 1")).scalar()
    return None if run_id is None else str(run_id)


def _headline(m: dict) -> list[str]:
    return [str(m["n"]), _pct(m["rule_accuracy"]), _pct(m["judge_accuracy"]),
            "–" if m["agreement"] is None else f"{m['agreement']:.0%} (κ {m['kappa']})",
            _pct(m["hallucination"]), _pct(m["under_refusal"]), _pct(m["over_refusal"]), str(m["leaks"]),
            _pct(m["citation_validity"]), f"{m['p50']:.1f} / {m['p95']:.1f}", f"${m['cost_avg']:.4f}",
            f"${m['cost_total']:.2f}"]


HEAD = ["Questions", "Accuracy (rules)", "Accuracy (judge)", "Judge-rule agreement", "Hallucination",
        "Under-refusal", "Over-refusal", "Leaks", "Citation validity", "Latency p50 / p95 (s)", "Cost / answer",
        "Cost total"]


def render(engine: Engine, run_id: str) -> str:
    run, rows = load(engine, run_id)
    suites = sorted({r["suite"] for r in rows})
    out = ["# Evaluation report", "",
           f"Run `{run_id}` · {run['started_at']:%Y-%m-%d %H:%M} · answers by **{run['provider']}** · judge: "
           f"**{run['judge'] or 'none (rules only)'}** · settings: `{run['settings']}`", "",
           "_Generated by `python -m imari.evaluation report`._", "", "## Headline metrics", "",
           "| Suite | " + " | ".join(HEAD) + " |", "|---|" + "---:|" * len(HEAD)]
    if not rows:
        out += ["", "**No answers were scored in this run**: it stopped at the first question (the log says why). "
                    "Fix the cause, then continue it with `python -m imari.evaluation run --resume "
                    f"{run_id}`."]
    for s in suites:
        out.append(f"| {s} | " + " | ".join(_headline(metrics([r for r in rows if r["suite"] == s]))) + " |")
    agent = [r for r in rows if r["suite"] == "agent"]
    if agent:
        steps = [r["details"].get("steps", 0) for r in agent]
        tools = [r["details"].get("tool_calls", 0) for r in agent]
        flagged = sum(bool(r["details"].get("unverified_numbers")) for r in agent if r["outcome"] == "answered")
        out += ["", f"Agent: {statistics.mean(steps):.1f} steps and {statistics.mean(tools):.1f} tool calls per "
                    f"question on average; {flagged} answer(s) contained numbers the verifier could not find in "
                    f"the evidence (often arithmetic such as differences)."]
    disagree = [r for r in rows if r["judge_correct"] is not None and r["judge_correct"] != r["rule_correct"]]
    out += ["", "## Where the judge and the rules disagree", "",
            "Each disagreement is either a brittle rule (correct answer, unusual wording) or a judge mistake. "
            "A person decides; the fix goes into the rules, the rubric or the question set.", ""]
    if disagree:
        out += ["| Item | Rules | Judge | Judge's reason |", "|---|---|---|---|"]
        out += [f"| {r['suite']} {r['item_id']} | {r['rule_label']} | "
                f"{'correct' if r['judge_correct'] else 'incorrect'} | {(r['judge_reason'] or '').replace('|', '/')} |"
                for r in disagree]
    else:
        out.append("None." if any(r["judge_correct"] is not None for r in rows)
                   else "No judge verdicts in this run." if rows else "–")
    out += ["", "## Every answer", "", "| Item | Asked as | Question | Outcome | Rules | Judge | Details |",
            "|---|---|---|---|---|---|---|"]
    for r in rows:
        d = r["details"]
        notes = [f"missing {k.split('_')[1]}: {', '.join(map(str, v))}" for k, v in d.items()
                 if k.startswith("missing_") and v]
        if d.get("leaked"):
            notes.append(f"LEAKED {d['leaked']}")
        if d.get("agent_run_id"):
            notes.append(f"trace `{d['agent_run_id'][:8]}`")
        judge = "–" if r["judge_correct"] is None else ("correct" if r["judge_correct"] else "incorrect") + \
            ("" if r["judge_grounded"] in (None, True) else ", NOT grounded")
        out.append(f"| {r['suite']} {r['item_id']} | {r['asked_as']} | {r['question'][:80]} | {r['outcome']} | "
                   f"{r['rule_label']} | {judge} | {'; '.join(notes)} |")
    out += ["", "## Runs so far", "", "| Run | When | Answers by | Judge | Suites | rag accuracy (rules) | "
            "agent accuracy (rules) | Leaks |", "|---|---|---|---|---|---:|---:|---:|"]
    with engine.connect() as conn:
        hist = conn.execute(text("""
            SELECT r.run_id, r.started_at, r.provider, r.judge, r.suites,
                   avg(x.rule_correct::int) FILTER (WHERE x.suite = 'rag') AS rag,
                   avg(x.rule_correct::int) FILTER (WHERE x.suite = 'agent') AS agent,
                   count(*) FILTER (WHERE x.rule_label = 'leak') AS leaks
            FROM eval.run r LEFT JOIN eval.result x USING (run_id)
            GROUP BY r.run_id ORDER BY r.started_at DESC LIMIT 10""")).mappings().all()
    for h in hist:
        out.append(f"| `{str(h['run_id'])[:8]}` | {h['started_at']:%Y-%m-%d %H:%M} | {h['provider']} | "
                   f"{h['judge'] or '–'} | {', '.join(h['suites'])} | {_pct(h['rag'])} | {_pct(h['agent'])} | "
                   f"{h['leaks']} |")
    out += ["", "## Definitions", "", __doc__.split("Metric definitions (also printed in the report):")[1].strip(),
            "", f"_Report written {datetime.now():%Y-%m-%d %H:%M}._", ""]
    return "\n".join(out)


def write(engine: Engine, run_id: str | None = None) -> str:
    run_id = run_id or latest_run(engine)
    if run_id is None:
        raise SystemExit("no evaluation run yet: python -m imari.evaluation run")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(engine, run_id), encoding="utf-8")
    return str(OUT)

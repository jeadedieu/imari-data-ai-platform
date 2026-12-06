"""
Ask the agent from the command line:

  python -m imari.agent "Which banks were below the 20% liquidity minimum in September 2026?"
  python -m imari.agent "..." --as institution:B001        act as a bank's own staff (row-level security)
  python -m imari.agent "..." --as viewer --provider ollama
  python -m imari.agent --trace <run_id>                    show a stored run step by step

The agent always runs with the API's least-privilege database role, as the chosen user.
"""
from __future__ import annotations

import argparse
import json
import textwrap

from sqlalchemy import text

from imari import config, db
from imari import llm as llm_mod
from imari.agent import core
from imari.api.access import Principal


def principal_from(spec: str) -> Principal:
    role, _, inst = spec.partition(":")
    return Principal(f"cli:{spec}", role, inst or None)


def show(steps) -> None:
    for s in steps:
        print(f"\n  step {s['step_no']} · {s['action']} · {'ok' if s['ok'] else 'ERROR'} · {s['latency_ms']:.0f} ms")
        if s.get("thought"):
            print(textwrap.indent(textwrap.fill(f"thought: {s['thought']}", 100), "    "))
        if s.get("input") and s["action"] != "final_answer":
            print(textwrap.indent(textwrap.fill(f"input: {json.dumps(s['input'])}", 100), "    "))
        if s.get("observation"):
            print(textwrap.indent(textwrap.shorten(s["observation"], 300), "    -> "))


def main() -> None:
    p = argparse.ArgumentParser(description="Imari supervisory data agent")
    p.add_argument("question", nargs="?")
    p.add_argument("--as", dest="who", default="analyst", help="role, or institution:<code> (default analyst)")
    p.add_argument("--provider", choices=["claude", "ollama"])
    p.add_argument("--steps", action="store_true", help="print every step")
    p.add_argument("--trace", metavar="RUN_ID", help="show a stored run")
    args = p.parse_args()
    config.setup_logging()
    engine = db.api_engine()

    if args.trace:
        with engine.connect() as conn:
            run = conn.execute(text("SELECT * FROM agent.run WHERE run_id = :r"), {"r": args.trace}).mappings().first()
            steps = conn.execute(text("SELECT * FROM agent.step WHERE run_id = :r ORDER BY step_no"),
                                 {"r": args.trace}).mappings().all()
        if not run:
            raise SystemExit("no such run")
        print(f"{run['question']}\n{run['principal']} · {run['status']} · {run['model']} · {run['steps']} steps")
        show(steps)
        print(f"\nANSWER:\n{textwrap.fill(run['answer'] or '', 100)}")
        return
    if not args.question:
        p.error("ask a question, or use --trace <run_id>")

    principal = principal_from(args.who)
    model = llm_mod.get(args.provider or (config.LLM_PROVIDER if config.LLM_PROVIDER != "extractive" else "claude"))
    r = core.run(engine, args.question, principal, model=model)
    if args.steps:
        show([vars(s) for s in r.steps])
    print(f"\n{textwrap.fill(r.answer, 100)}\n")
    print(f"status: {r.status} · {len(r.steps)} steps ({r.tool_calls} tool calls) · {r.model} · "
          f"{r.latency_ms / 1000:.1f} s" + (f" · est. cost ${r.cost_usd:.4f}" if r.cost_usd else ""))
    if r.unverified_numbers:
        print(f"warning: numbers not found in the evidence: {', '.join(r.unverified_numbers)}")
    print(f"trace: python -m imari.agent --trace {r.run_id}")


if __name__ == "__main__":
    main()
